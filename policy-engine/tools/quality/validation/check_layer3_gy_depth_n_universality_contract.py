"""Aggregate GY-N10 proof evidence from canonical PolicyOS owners.

This validator extends the existing N4, N8, N10a, composition, and recursive-cycle
validators.  It does not implement a second generation-cycle controller.  Task 12
intentionally emits only an in-memory ``proof_runs_pending`` payload; Task 13 will
attach the three owner-produced plain-language runs and register the frozen artifact.
"""

from __future__ import annotations

from time import perf_counter as _timing_perf_counter

_TIMING_STARTED_AT = _timing_perf_counter()

# Completed-work terminals per mode, owned here because this module's own return mapping is the
# only place that knows them. ``corrupt_field_drift_check`` reports "fail" when no mutation
# SURVIVED (the correct outcome) and "pass" when one did, while ``_main_report`` returns
# ``1 if status == "fail" else 0`` -- so this lane's healthy terminal is exit 1 and its DEFECT
# terminal is exit 0. The default {0} would admit exactly the failures and reject the good runs.
TIMING_HEALTHY_TERMINAL_EXIT_CODES: dict[str, list[int]] = {
    "corrupt-field-drift-check": [1],
}

import asyncio
import contextlib
import copy
import functools
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from collections.abc import (
    Callable,
    Iterator,
    Mapping,
    MutableMapping,
    Sequence,
)
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

from tools.lib.timing import parse_args_for_timing, run_timed_entrypoint
from tools.quality.validation.universality_preflight import (
    installed_universality_world_model,
    resolve_universality_owner_root,
)

# This is intentionally before argparse, artifact reads, caches, and PolicyOS owner imports.
try:
    REPO_ROOT = resolve_universality_owner_root(Path(__file__))
except Exception as exc:  # pragma: no cover - exercised by a fresh child process
    error = str(exc)
    code = error.partition(":")[0] or type(exc).__name__
    sys.stderr.write(
        json.dumps(
            {"issues": [{"code": code, "error": error}], "status": "fail"},
            sort_keys=True,
        )
        + "\n"
    )
    raise SystemExit(1) from exc

import argparse  # noqa: E402

from pydantic import ValidationError  # noqa: E402

from polisyos.pdc import (  # noqa: E402
    GY_COMPARISON_PROJECTION_SCHEMA_VERSION,
    GY_CONTENT_HASH_EXCLUDED_FIELDS,
    GY_VERIFICATION_COMPARISON_RULE_VERSION,
    GyComparisonAdmission,
    GyComparisonOwnerRule,
    GyComparisonProjectionPlan,
    build_gy_comparison_projection_plan,
    build_gy_comparison_projection_plan_from_manifest,
    gy_comparison_content_hash,
    gy_content_hash,
    gy_recorded_content_hash,
    is_gy_content_hash_excluded_field,
    is_gy_declared_non_authority_block,
    reconcile_gy_comparison_projection,
    strip_gy_volatile_fields,
)
from polisyos.pdc._impl.gy_waist import (  # noqa: E402
    GyOperationalReconciliationError,
)
from polisyos.runtime.quality.promotion_sequence import (  # noqa: E402
    CANONICAL_PROMOTION_VERIFICATION_COMPARISON_HISTORY_OWNER_RULE,
    CANONICAL_PROMOTION_VERIFICATION_COMPARISON_OWNER_RULE,
    CANONICAL_PROMOTION_VERIFICATION_COMPARISON_RULE,
    CanonicalPromotionReceipt,
    canonical_promotion_comparison_admission_from_proof,
    canonical_promotion_receipt_semantic_projection,
    canonical_promotion_verification_comparison_owner_rule_registry,
    parse_canonical_promotion_history_receipt,
    prove_canonical_promotion_receipt_for_comparison,
)
from tools.quality.validation import (
    current_depth_candidate as _current_depth_candidate,  # noqa: E402
)
from tools.quality.validation.layer3_gy_n10_compiler_characterization import (  # noqa: E402
    _BASE_COMPILER_CHARACTERIZATION_MATRIX as _BASE_COMPILER_CHARACTERIZATION_MATRIX,
)
from tools.quality.validation.layer3_gy_n10_compiler_characterization import (  # noqa: E402
    _STRUCTURED_CAPABILITY_MODES,
    _SUPERSEDED_CHARACTERIZATION_PROBE_IDS,
    COMPILER_CHARACTERIZATION_MATRIX,
    STRUCTURED_CAPABILITY_SCHEMA,
    STRUCTURED_COMPILER_CAPABILITY_MATRIX,
    _classify_structured_capability_response,
    _structured_conformance_probe_id,
)
from tools.quality.validation.layer3_gy_n10_compiler_characterization import (  # noqa: E402
    _structured_capability_payload_valid as _structured_capability_payload_valid,
)

if TYPE_CHECKING:
    from polisyos.runtime.quality.confidence_ledger import ConfidenceLedgerSession
    from polisyos.runtime.quality.generation_cycle import ValuePortObservation
    from tools.quality.validation.substrate_source_context import CandidateSubstrateSourceContext

SCHEMA_VERSION = "policyos.policy_design_case.gy_n10.depth_n_universality.v1"
RULE_VERSION = "policyos.layer3.gy.n10.depth_n_universality.v1"

_COMPARISON_IDENTITY_FIELDS = frozenset(
    {
        "comparison_admission_manifest",
        "comparison_content_hash",
        "comparison_projection_schema_version",
        "comparison_rule_version",
    }
)

_DEPTH_PROMOTION_SUMMARY_COMPARISON_RULE = (
    "tools.quality.validation.check_layer3_gy_depth_n_universality_contract."
    "verified_promotion_summary.v1"
)

_DEPTH_CONTROLLED_RECORDING_COMPARISON_HISTORY_RULE = (
    "tools.quality.validation.check_layer3_gy_depth_n_universality_contract."
    "controlled_recording_verification_projection.v1"
)

_DEPTH_CONTROLLED_RECORDING_COMPARISON_RULE = (
    "tools.quality.validation.check_layer3_gy_depth_n_universality_contract."
    "controlled_recording_verification_projection.v2"
)

PRODUCER = "tools.quality.validation.check_layer3_gy_depth_n_universality_contract"
OUTPUT_PATH = "architecture/policy_design_case/layer3_gy_depth_n_universality_contract.json"

N4_PATH = "architecture/policy_design_case/layer3_gy_design_generation_contract.json"
FORK_B_PATH = "architecture/policy_design_case/layer3_gy_n10_cg1_l2_relation_census.json"
N8_PATH = "architecture/policy_design_case/layer3_gy_value_gate_contract.json"
N10A_CENSUS_PATH = "architecture/policy_design_case/layer3_gy_second_domain_census.json"
N10A_PACK_PATH = "architecture/policy_design_case/layer3_gy_second_domain_pack.json"
N10A_SMOKE_PATH = (
    "architecture/policy_design_case/layer3_gy_second_domain_smoke_design_problem.json"
)
N10A_TRACE_PATH = "architecture/policy_design_case/layer3_gy_second_domain_cycle_entry_trace.json"
N10A_GAPS_PATH = "architecture/policy_design_case/layer3_gy_second_domain_free_grow_gaps.json"
COMPOSITION_PATH = "architecture/policy_design_case/layer3_gy_composition_certificates.json"
_COMPOSITION_DEPTH_COMPARISON_RULE = "policyos.layer3.gy.n10.composition_depth_comparison.v1"
WMR_REISSUE_REGISTRY_PATH = "architecture/production_quality/gy_n10_wmr_reissue_registry.toml"

PROOF_MODEL_ID = "moonshotai/Kimi-K2.6"
PROOF_COMPILER_MODEL_PLAN = ("moonshotai/Kimi-K2.6",)

PLAIN_LANGUAGE_PROOF_REQUESTS = {
    "first_vertical": (
        "Design a policy to improve average household income and MSME survival in "
        "Ukraine under wartime fiscal constraints, considering a state-backed credit "
        "guarantee, and identify every evidence gap before recommendation."
    ),
    "education": (
        "Increase years of schooling and tertiary enrollment using evidence-backed "
        "teaching or learning interventions; do not assume that an education ministry "
        "can write to any simulation lever."
    ),
    "unseen": (
        "Reduce residential peak electricity demand and particulate emissions during "
        "heat waves without shifting costs onto low-income renters."
    ),
}
UNIVERSALITY_TERMINAL_EXPECTATION = {
    "required_domain_roles": list(PLAIN_LANGUAGE_PROOF_REQUESTS),
    "terminal_policy": "typed_honest_terminal_with_owner_route",
    "minimum_distinct_degradation_classes": 2,
    "acquisition_route_kind": "n7_requirement_gap",
    "exact_terminal_pins": False,
}
_PROOF_CAPTURE_JOURNAL_DIR = Path(".tmp/gy-n10-stage4-proof")
_PROOF_COMPILER_CAPTURE_ENV = {
    "POLISYOS_LLM_GATEWAY_TIMEOUT_S": "600",
    "POLISYOS_LLM_GATEWAY_MAX_RETRIES": "3",
    "POLISYOS_LLM_CACHE_TTL_S": "0",
    "POLISYOS_LLM_CACHE_MAXSIZE": "0",
}
_N4_CAPTURE_ENV = {
    "POLISYOS_LLM_GATEWAY_TIMEOUT_S": "300",
    "POLISYOS_LLM_GATEWAY_MAX_RETRIES": "3",
    "POLISYOS_DRAFTER_PASS_TIMEOUT_S": "300",
    "POLISYOS_DRAFTER_PASS_RETRY_COUNT": "3",
    "POLISYOS_FORMALIZER_LLM_TIMEOUT_S": "300",
    "POLISYOS_FORMALIZER_LLM_RETRIES": "5",
    "POLISYOS_CRITIC_LLM_TIMEOUT_S": "300",
    "POLISYOS_CRITIC_LLM_RETRIES": "5",
    "POLISYOS_N4_TERMINAL_SALVAGE_RETRIES": "2",
    "POLISYOS_N4_TERMINAL_SALVAGE_BACKOFF_BASE_S": "10",
    "POLISYOS_N4_PREWARM_CG1_INDEX": "1",
    "POLISYOS_LLM_CACHE_TTL_S": "300",
    "POLISYOS_LLM_CACHE_MAXSIZE": "128",
    "POLISYOS_FORMALIZER_SCHEMA_HEALING_MODE": "audit",
    "POLISYOS_GY_N4_LEVER_SLICE_TOP_K": "20",
    "POLISYOS_GY_N4_LEVER_SLICE_MAX_CHARS": "3000",
}
_NO_CONTEXT_N4_RECORDING_SCHEMA_VERSION = (
    "policyos.layer3.gy.n10.no_context_generation_recording.v1"
)
_LEGACY_DOMAIN_RUN_RECORDING_SCHEMA_VERSION = "policyos.layer3.gy.n10.domain_run_recording.v1"
_DOMAIN_RUN_RECORDING_SCHEMA_VERSION = "policyos.layer3.gy.n10.domain_run_recording.v2"
_LEGACY_COMPILER_RECORDING_SCHEMA_VERSION = "policyos.layer3.gy.n10.compiler_recording.v1"
_COMPILER_RECORDING_SCHEMA_VERSION = "policyos.layer3.gy.n10.compiler_recording.v2"
_AUTHORITY_SOURCE_ADMISSION_SCHEMA_VERSION = "policyos.layer3.gy.n10.authority_source_admission.v1"
_AUTHORITY_SOURCE_REQUIRED_PREDECESSOR_RECORDING_HASHES = {
    "education": ("sha256:078ad47ce8854025828397e6bbccedf191631b4be59603b58879cf8575b652c6"),
    "first_vertical": ("sha256:6e2cf96da2505a54b68ed9abd1924f45c881e6101f30ae1202e1282113921c5f"),
    "unseen": ("sha256:92ad045ed043c551d47fe15aa39c0612728429e8f4470a1be3491810b77e2824"),
}


CurrentDepthProofVerificationReport = _current_depth_candidate.CurrentDepthProofVerificationReport


_UPSTREAM_PATHS = (
    N4_PATH,
    FORK_B_PATH,
    N8_PATH,
    "architecture/policy_design_case/layer3_gx_pinned_request.json",
    "architecture/policy_design_case/layer3_gy_data_state_substrate_contract.json",
    N10A_CENSUS_PATH,
    N10A_PACK_PATH,
    N10A_SMOKE_PATH,
    N10A_TRACE_PATH,
    N10A_GAPS_PATH,
    COMPOSITION_PATH,
    "architecture/generated_artifacts.toml",
)


class UniversalityContractError(RuntimeError):
    """Raised when a capstone payload cannot be derived honestly."""

    def __init__(
        self,
        message: str,
        *,
        replay_drift: GyOperationalReconciliationError | None = None,
    ) -> None:
        if replay_drift is not None and type(replay_drift) is not GyOperationalReconciliationError:
            raise TypeError("universality_replay_drift_provenance_invalid")
        self._replay_drift = replay_drift
        super().__init__(message)

    @property
    def safe_replay_drift_detail(self) -> str | None:
        """Return only an owner-created, identity-only replay diagnostic."""

        if self._replay_drift is None:
            return None
        if type(self._replay_drift) is not GyOperationalReconciliationError:
            return None
        return (
            "authority_source_controlled_replay_recording_drift:" + self._replay_drift.safe_detail
        )


def _gateway_request_snapshot(request: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return _current_depth_candidate.gateway_request_snapshot(request)
    except ValueError as exc:
        raise UniversalityContractError(str(exc)) from exc


class _RecordingGateway(_current_depth_candidate.RecordingGateway):
    def __init__(
        self,
        inner: object,
        *,
        journal_path: Path | None = None,
        journal_context: Mapping[str, Any] | None = None,
        source_context: CandidateSubstrateSourceContext | None = None,
    ) -> None:
        super().__init__(
            inner,
            journal_path=journal_path,
            journal_context=journal_context,
            source_context=source_context,
            error_factory=UniversalityContractError,
            snapshot_request=_gateway_request_snapshot,
            semantic_hash=_semantic_hash,
            normalize_response=_normalized_gateway_response,
            append_jsonl=_append_jsonl,
        )


class _CompilerCharacterizationGateway:
    """Overlay approved request controls without inspecting or changing responses."""

    _ALLOWED_REQUEST_PARAMETERS = frozenset({"max_tokens", "reasoning_split", "seed"})

    def __init__(
        self,
        inner: object,
        *,
        request_parameters: Mapping[str, Any],
        system_suffix: str | None = None,
        provider_schema_mode: str | None = None,
    ) -> None:
        unsupported = set(request_parameters) - self._ALLOWED_REQUEST_PARAMETERS
        if unsupported:
            raise UniversalityContractError(
                "compiler_characterization_parameter_unsupported:" + ",".join(sorted(unsupported))
            )
        self._inner = inner
        self._request_parameters = dict(request_parameters)
        self._system_suffix = system_suffix.strip() if system_suffix else None
        if provider_schema_mode not in {
            None,
            "provider_tool_schema",
            "response_format_json_schema_with_tool",
        }:
            raise UniversalityContractError(
                f"compiler_provider_schema_mode_unknown:{provider_schema_mode}"
            )
        self._provider_schema_mode = provider_schema_mode

    async def list_model_ids(self, *, timeout: float | None = None) -> list[str]:
        method = getattr(self._inner, "list_model_ids", None)
        if not callable(method):
            raise UniversalityContractError("compiler_gateway_models_endpoint_missing")
        return [str(item) for item in await method(timeout=timeout)]

    async def generate(self, **kwargs: Any) -> object:
        method = getattr(self._inner, "generate", None)
        if not callable(method):
            raise UniversalityContractError("compiler_gateway_generate_missing")
        effective = dict(kwargs)
        if self._system_suffix is not None:
            system = effective.get("system")
            if not isinstance(system, str) or not system.strip():
                raise UniversalityContractError("compiler_characterization_system_prompt_missing")
            if self._system_suffix not in system:
                effective["system"] = f"{system}\n\n{self._system_suffix}"
        if self._provider_schema_mode is not None:
            from polisyos.runtime.http.services.control.nl_pipeline import (
                design_problem_provider_constraint_schema,
            )

            provider_schema = design_problem_provider_constraint_schema()
            tools = copy.deepcopy(effective.get("tools"))
            if not isinstance(tools, list) or len(tools) != 1:
                raise UniversalityContractError("compiler_provider_schema_tool_denominator_invalid")
            function = _mapping(_mapping(tools[0]).get("function"))
            if function.get("name") != "emit_design_problem":
                raise UniversalityContractError("compiler_provider_schema_tool_owner_mismatch")
            function["parameters"] = copy.deepcopy(provider_schema)
            tools[0]["function"] = function
            effective["tools"] = tools
            if self._provider_schema_mode == ("response_format_json_schema_with_tool"):
                effective["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "policyos_design_problem",
                        "strict": True,
                        "schema": copy.deepcopy(provider_schema),
                    },
                }
        effective.update(self._request_parameters)
        response = await method(**effective)
        if self._provider_schema_mode == "response_format_json_schema_with_tool":
            raw = getattr(response, "raw", None)
            events = raw.get("_gateway_degraded_events") if isinstance(raw, Mapping) else None
            if isinstance(events, list) and any(
                isinstance(event, Mapping)
                and event.get("reason") == "response_format_unsupported_retry_plain_json"
                for event in events
            ):
                raise UniversalityContractError("compiler_structured_output_degraded")
        return response


class _FreshRecordingSpanGateway(_current_depth_candidate.FreshRecordingSpanGateway):
    def __init__(
        self,
        *,
        model_id: str,
        journal_path: Path | None = None,
        journal_context: Mapping[str, Any] | None = None,
        source_context: CandidateSubstrateSourceContext | None = None,
    ) -> None:
        super().__init__(
            model_id=model_id,
            journal_path=journal_path,
            journal_context=journal_context,
            source_context=source_context,
            error_factory=UniversalityContractError,
            snapshot_request=_gateway_request_snapshot,
            semantic_hash=_semantic_hash,
            normalize_response=_normalized_gateway_response,
            append_jsonl=_append_jsonl,
        )


class _ReplayGateway(_current_depth_candidate.ReplayGateway):
    def __init__(self, recording: Mapping[str, Any]) -> None:
        super().__init__(
            recording,
            error_factory=UniversalityContractError,
            snapshot_request=_gateway_request_snapshot,
            semantic_hash=_semantic_hash,
            response_from_payload=_gateway_response_from_payload,
        )


def _normalized_gateway_response(response: object) -> dict[str, Any]:
    """Project provider output bytes without operational clocks or transport ids."""

    return _current_depth_candidate.normalized_gateway_response(
        response,
        error_factory=UniversalityContractError,
    )


_gateway_response_from_payload = _current_depth_candidate.gateway_response_from_payload


_gateway_finish_reason = _current_depth_candidate.gateway_finish_reason


def _classify_compiler_characterization_outcome(
    *,
    error_code: str | None,
    response_payload: Mapping[str, Any],
) -> str:
    """Classify unchanged strict-owner evidence without repairing model output."""

    if error_code is None:
        return "clean_complete_schema_valid_entailment_pass"
    if error_code == "design_problem_output_truncated":
        return "truncated"
    for call in _mappings(response_payload.get("tool_calls")):
        envelope = _mapping(call.get("error_envelope"))
        if envelope.get("reason") != "tool_call_arguments_parse_error":
            continue
        preview = str(_mapping(envelope.get("details")).get("arguments_preview") or "")
        if preview.strip() and not preview.lstrip().startswith(("{", "[")):
            return "reasoning_wrapped"
    if response_payload:
        return "schema_invalid"
    return "provider_refused"


def _structured_capability_request(mode: str) -> dict[str, Any]:
    """Build one provider-native capability request without response adaptation."""

    if mode not in _STRUCTURED_CAPABILITY_MODES:
        raise UniversalityContractError(f"structured_capability_mode_unknown:{mode}")
    schema = copy.deepcopy(STRUCTURED_CAPABILITY_SCHEMA)
    request: dict[str, Any] = {
        "system": (
            "Emit exactly one conformance probe through the requested native carrier. "
            "Follow the supplied schema without adding fields."
        ),
        "user": (
            "Return the PolicyOS conformance probe. Prefer leaving completion "
            "alternatives absent unless the active schema requires one."
        ),
        "temperature": 0.0,
        "max_tokens": 256,
    }
    if mode in {
        "loose_tool",
        "strict_tool",
        "response_format_json_schema_with_tool",
        "structured_outputs_json_with_tool",
    }:
        function: dict[str, Any] = {
            "name": "emit_conformance_probe",
            "description": "Emit the provider conformance probe.",
            "parameters": copy.deepcopy(schema),
        }
        if mode == "strict_tool":
            function["strict"] = True
        request["tools"] = [{"type": "function", "function": function}]
        request["tool_choice"] = {
            "type": "function",
            "function": {"name": "emit_conformance_probe"},
        }
    if mode in {
        "response_format_json_schema",
        "response_format_json_schema_with_tool",
    }:
        request["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": "policyos_conformance_probe",
                "strict": True,
                "schema": copy.deepcopy(schema),
            },
        }
    if mode == "structured_outputs_json_with_tool":
        request["structured_outputs"] = {"json": copy.deepcopy(schema)}
    return request


async def _probe_structured_compiler_capability(
    repo_root: Path,
    *,
    probe_id: str,
    model_id: str,
    mode: str,
) -> dict[str, Any]:
    """Run one fresh-client provider capability probe and persist its denominator row."""

    from polisyos.scientist.orchestration.llm.factory import (
        create_traced_gateway_client,
    )

    started = time.monotonic()
    journal_path = repo_root / _PROOF_CAPTURE_JOURNAL_DIR / "structured_capabilities.jsonl"
    request = _structured_capability_request(mode)
    client = create_traced_gateway_client(
        model_name=model_id,
        run_id=f"gy_n10_stage4_structured_capability_{probe_id}",
        model_variant_id="gy-n10-stage4-structured-capability",
    )
    response: object | None = None
    error_type: str | None = None
    error_message: str | None = None
    if client is None:
        error_type = "GatewayUnavailable"
        error_message = "No configured gateway client was available."
    else:
        try:
            response = await client.generate(**request)
        except RuntimeError as exc:
            error_type = type(exc).__name__
            error_message = str(exc)
        finally:
            close = getattr(client, "aclose", None)
            if callable(close):
                await close()
    if response is None:
        classification = {
            "carrier_kind": "provider_refusal",
            "constraint_status": "provider_refused",
            "usable_for_compiler": False,
            "degraded_reasons": [],
        }
        response_payload: dict[str, Any] = {}
    else:
        classification = _classify_structured_capability_response(response)
        response_payload = _normalized_gateway_response(response)
        _append_jsonl(
            repo_root / _PROOF_CAPTURE_JOURNAL_DIR / "structured_capabilities_raw.jsonl",
            {
                "schema_version": ("policyos.layer3.gy.n10.structured_capability_raw.v1"),
                "event": "compiler_structured_capability_response_captured",
                "probe_id": probe_id,
                "model_id": model_id,
                "mode": mode,
                "request_content_hash": _semantic_hash(request),
                "response": response_payload,
                **classification,
            },
        )
    usage = _mapping(response_payload.get("usage"))
    row = {
        "schema_version": "policyos.layer3.gy.n10.structured_capability.v1",
        "event": "compiler_structured_capability_probe_completed",
        "probe_id": probe_id,
        "model_id": model_id,
        "mode": mode,
        "request_content_hash": _semantic_hash(request),
        "schema_content_hash": _semantic_hash(STRUCTURED_CAPABILITY_SCHEMA),
        **classification,
        "finish_reason": response_payload.get("finish_reason"),
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "completion_tokens": int(usage.get("completion_tokens") or 0),
        "total_tokens": int(usage.get("total_tokens") or 0),
        "response_content_hash": (_semantic_hash(response_payload) if response_payload else None),
        "error_type": error_type,
        "error_message": error_message,
        "wall_time_seconds": round(max(0.0, time.monotonic() - started), 6),
    }
    _append_jsonl(journal_path, row)
    return row


def _completed_structured_capability_probes(
    repo_root: Path,
) -> dict[str, dict[str, Any]]:
    """Load terminal capability rows for restart-safe characterization."""

    path = repo_root / _PROOF_CAPTURE_JOURNAL_DIR / "structured_capabilities.jsonl"
    if not path.is_file():
        return {}
    rows: dict[str, dict[str, Any]] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        if not raw_line.strip():
            continue
        try:
            row = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            raise UniversalityContractError(
                "compiler_structured_capability_journal_invalid"
            ) from exc
        if not isinstance(row, Mapping) or row.get("event") != (
            "compiler_structured_capability_probe_completed"
        ):
            continue
        probe_id = str(row.get("probe_id") or "")
        if not probe_id:
            raise UniversalityContractError("compiler_structured_capability_probe_id_missing")
        rows[probe_id] = dict(row)
    return rows


async def _characterize_structured_compiler_capabilities(
    repo_root: Path,
) -> dict[str, Any]:
    """Measure all supported native structured-output carriers once."""

    completed = _completed_structured_capability_probes(repo_root)
    rows: list[dict[str, Any]] = []
    for spec in STRUCTURED_COMPILER_CAPABILITY_MATRIX:
        probe_id = str(spec["probe_id"])
        model_id = str(spec["model_id"])
        mode = str(spec["mode"])
        prior = completed.get(probe_id)
        if prior is not None:
            if (
                prior.get("model_id") != model_id
                or prior.get("mode") != mode
                or prior.get("schema_content_hash") != _semantic_hash(STRUCTURED_CAPABILITY_SCHEMA)
            ):
                raise UniversalityContractError(
                    f"compiler_structured_capability_identity_drift:{probe_id}"
                )
            rows.append(dict(prior))
            continue
        row = await _probe_structured_compiler_capability(
            repo_root,
            probe_id=probe_id,
            model_id=model_id,
            mode=mode,
        )
        rows.append(row)
    return {
        "schema_version": "policyos.layer3.gy.n10.structured_capability_summary.v1",
        "status": "pass",
        "issues": [],
        "probe_count": len(rows),
        "rows": rows,
        "usable_modes": [
            {
                "model_id": row["model_id"],
                "mode": row["mode"],
            }
            for row in rows
            if row.get("usable_for_compiler") is True
        ],
    }


async def _characterize_compiler_probe(
    repo_root: Path,
    *,
    probe_id: str,
    phase: str,
    role: str,
    model_id: str,
    prompt_variant: str,
    system_suffix: str | None,
    request_parameters: Mapping[str, Any],
    provider_schema_mode: str | None = None,
) -> dict[str, Any]:
    """Run one shadow compiler probe through every unchanged admission owner."""

    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.http.services.control.nl_pipeline import (
        build_design_problem_from_nl_request,
    )
    from polisyos.runtime.quality.design_problem import DesignProblemAuthorityError
    from polisyos.scientist.orchestration.llm.factory import (
        create_traced_gateway_client,
    )
    from polisyos.scientist.validation.citation_faithfulness import (
        SPAN_SUPPORT_GATEWAY_MODEL_ID,
    )

    started = time.monotonic()
    journal_stem = (
        "structured_conformance" if provider_schema_mode is not None else "characterization"
    )
    raw_journal_path = repo_root / _PROOF_CAPTURE_JOURNAL_DIR / f"{journal_stem}_raw.jsonl"
    result_journal_path = repo_root / _PROOF_CAPTURE_JOURNAL_DIR / f"{journal_stem}.jsonl"
    inner = create_traced_gateway_client(
        model_name=model_id,
        run_id=f"gy_n10_stage4_characterization_{probe_id}",
        model_variant_id="gy-n10-stage4-characterization",
    )
    error_code: str | None = None
    error_message: str | None = None
    error_type: str | None = None
    problem: object | None = None
    recorder: _RecordingGateway | None = None
    span_gateway: _FreshRecordingSpanGateway | None = None
    if inner is None:
        error_code = "compiler_characterization_gateway_unavailable"
        error_message = "No configured gateway client was available."
        error_type = "GatewayUnavailable"
    else:
        recorder = _RecordingGateway(
            inner,
            journal_path=raw_journal_path,
            journal_context={
                "characterization": True,
                "phase": phase,
                "probe_id": probe_id,
                "role": role,
                "model_id": model_id,
                "prompt_variant": prompt_variant,
                "request_parameters": dict(request_parameters),
                "provider_schema_mode": provider_schema_mode,
            },
        )
        gateway = _CompilerCharacterizationGateway(
            recorder,
            request_parameters=request_parameters,
            system_suffix=system_suffix,
            provider_schema_mode=provider_schema_mode,
        )
        span_gateway = _FreshRecordingSpanGateway(
            model_id=SPAN_SUPPORT_GATEWAY_MODEL_ID,
            journal_path=raw_journal_path,
            journal_context={
                "characterization": True,
                "phase": phase,
                "probe_id": probe_id,
                "role": role,
                "compiler_model_id": model_id,
                "prompt_variant": prompt_variant,
                "provider_schema_mode": provider_schema_mode,
            },
        )
        try:
            problem = await build_design_problem_from_nl_request(
                nl_request=PLAIN_LANGUAGE_PROOF_REQUESTS[role],
                context=_proof_compiler_context(role),
                model_name=model_id,
                gateway_client=gateway,
                span_support_client=span_gateway,
            )
        except DesignProblemAuthorityError as exc:
            error_code = exc.code
            error_message = str(exc)
            error_type = type(exc).__name__
        except UniversalityContractError as exc:
            error_code = str(exc).partition(":")[0]
            error_message = str(exc)
            error_type = type(exc).__name__
        except RuntimeError as exc:  # gateway/provider refusal, not an owner admission
            error_code = type(exc).__name__
            error_message = str(exc)
            error_type = type(exc).__name__
        finally:
            close = getattr(inner, "aclose", None)
            if callable(close):
                await close()

    response_payload = (
        _mapping(recorder.calls[-1].get("response"))
        if recorder is not None and recorder.calls
        else {}
    )
    usage = _mapping(response_payload.get("usage"))
    outcome = _classify_compiler_characterization_outcome(
        error_code=error_code,
        response_payload=response_payload,
    )
    schema_status = "not_reached"
    entailment_status = "not_reached"
    if problem is not None:
        schema_status = "pass"
        entailment_status = "pass"
    elif error_code and (
        error_code.startswith("design_problem_admissibility_")
        or error_code == "invented_admissibility"
    ):
        schema_status = "pass"
        entailment_status = "refused"
    elif error_code == "design_problem_validation_failed":
        schema_status = "refused"
    row = {
        "schema_version": "policyos.layer3.gy.n10.compiler_characterization.v1",
        "event": "compiler_characterization_probe_completed",
        "phase": phase,
        "probe_id": probe_id,
        "role": role,
        "model_id": model_id,
        "prompt_variant": prompt_variant,
        "provider_schema_mode": provider_schema_mode,
        "request_parameters": dict(request_parameters),
        "outcome": outcome,
        "finish_reason": response_payload.get("finish_reason"),
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "completion_tokens": int(usage.get("completion_tokens") or 0),
        "total_tokens": int(usage.get("total_tokens") or 0),
        "response_content_hash": (_semantic_hash(response_payload) if response_payload else None),
        "error_code": error_code,
        "error_message": error_message,
        "error_type": error_type,
        "schema_status": schema_status,
        "entailment_status": entailment_status,
        "span_call_count": len(span_gateway.calls) if span_gateway is not None else 0,
        "design_problem_ref": (
            gy_content_hash(problem.model_dump(mode="json")) if problem is not None else None
        ),
        "wall_time_seconds": round(max(0.0, time.monotonic() - started), 6),
    }
    _append_jsonl(result_journal_path, row)
    return row


def _completed_characterization_probes(repo_root: Path) -> dict[str, dict[str, Any]]:
    """Load restart-safe terminal probe rows without treating summaries as evidence."""

    path = repo_root / _PROOF_CAPTURE_JOURNAL_DIR / "characterization.jsonl"
    if not path.is_file():
        return {}
    completed: dict[str, dict[str, Any]] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        if not raw_line.strip():
            continue
        try:
            row = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            raise UniversalityContractError("compiler_characterization_journal_invalid") from exc
        if not isinstance(row, Mapping):
            continue
        if row.get("event") != "compiler_characterization_probe_completed":
            continue
        probe_id = str(row.get("probe_id") or "")
        if not probe_id:
            raise UniversalityContractError("compiler_characterization_probe_id_missing")
        completed[probe_id] = dict(row)
    return completed


def _reuse_characterization_probe(
    completed: Mapping[str, Mapping[str, Any]],
    *,
    probe_id: str,
    model_id: str,
    prompt_variant: str,
    request_parameters: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Reuse a terminal row only when its effective request identity still matches."""

    prior = completed.get(probe_id)
    if prior is None:
        return None
    prior_variant = str(prior.get("prompt_variant") or "generic_collection_invariant_v1")
    if (
        str(prior.get("model_id") or "") != model_id
        or prior_variant != prompt_variant
        or _mapping(prior.get("request_parameters")) != dict(request_parameters)
    ):
        raise UniversalityContractError(
            f"compiler_characterization_probe_identity_drift:{probe_id}"
        )
    reused = dict(prior)
    reused.setdefault("prompt_variant", prior_variant)
    return reused


def _characterization_system_suffix(prompt_variant: str) -> str | None:
    """Resolve prompt variants from the compiler owner, never a validator copy."""

    if prompt_variant == "generic_collection_invariant_v1":
        return None
    if prompt_variant == "source_semantics_non_strengthening_v1":
        from polisyos.runtime.http.services.control.nl_pipeline import (
            design_problem_compiler_source_semantics_invariant,
        )

        return design_problem_compiler_source_semantics_invariant()
    if prompt_variant == "optional_structure_completeness_v1":
        from polisyos.runtime.http.services.control.nl_pipeline import (
            design_problem_compiler_optional_structure_invariant,
        )

        return design_problem_compiler_optional_structure_invariant()
    raise UniversalityContractError(
        f"compiler_characterization_prompt_variant_unknown:{prompt_variant}"
    )


async def _characterize_compiler_conformance(repo_root: Path) -> dict[str, Any]:
    """Measure the finite model/request matrix, then confirm one config on all roles."""

    completed = _completed_characterization_probes(repo_root)
    matrix_by_probe_id = {str(spec["probe_id"]): spec for spec in COMPILER_CHARACTERIZATION_MATRIX}
    rows: list[dict[str, Any]] = []
    for spec in COMPILER_CHARACTERIZATION_MATRIX:
        probe_id = str(spec["probe_id"])
        model_id = str(spec["model_id"])
        prompt_variant = str(spec["prompt_variant"])
        request_parameters = _mapping(spec["request_parameters"])
        reused = _reuse_characterization_probe(
            completed,
            probe_id=probe_id,
            model_id=model_id,
            prompt_variant=prompt_variant,
            request_parameters=request_parameters,
        )
        if reused is not None:
            rows.append(reused)
            continue
        row = await _characterize_compiler_probe(
            repo_root,
            probe_id=probe_id,
            phase="matrix",
            role="first_vertical",
            model_id=model_id,
            prompt_variant=prompt_variant,
            system_suffix=_characterization_system_suffix(prompt_variant),
            request_parameters=request_parameters,
        )
        rows.append(row)
        completed[probe_id] = row

    clean_rows = sorted(
        (
            row
            for row in rows
            if row["outcome"] == "clean_complete_schema_valid_entailment_pass"
            and row["probe_id"] not in _SUPERSEDED_CHARACTERIZATION_PROBE_IDS
        ),
        key=lambda row: (
            int(_mapping(row["request_parameters"]).get("max_tokens") or 0),
            bool(_mapping(row["request_parameters"]).get("reasoning_split")),
            str(row["model_id"]),
        ),
    )
    winning_row: dict[str, Any] | None = None
    winning_confirmations: list[dict[str, Any]] = []
    for candidate in clean_rows:
        confirmations: list[dict[str, Any]] = []
        candidate_spec = matrix_by_probe_id[str(candidate["probe_id"])]
        confirmation_repetitions = int(candidate_spec.get("confirmation_repetitions") or 1)
        for role in PLAIN_LANGUAGE_PROOF_REQUESTS:
            for repetition in range(1, confirmation_repetitions + 1):
                probe_id = f"{candidate['probe_id']}-confirm-{role}"
                if confirmation_repetitions > 1:
                    probe_id = f"{probe_id}-r{repetition}"
                model_id = str(candidate["model_id"])
                prompt_variant = str(candidate["prompt_variant"])
                request_parameters = _mapping(candidate["request_parameters"])
                reused = _reuse_characterization_probe(
                    completed,
                    probe_id=probe_id,
                    model_id=model_id,
                    prompt_variant=prompt_variant,
                    request_parameters=request_parameters,
                )
                if reused is None:
                    reused = await _characterize_compiler_probe(
                        repo_root,
                        probe_id=probe_id,
                        phase="stability_confirmation",
                        role=role,
                        model_id=model_id,
                        prompt_variant=prompt_variant,
                        system_suffix=_characterization_system_suffix(prompt_variant),
                        request_parameters=request_parameters,
                    )
                    completed[probe_id] = reused
                confirmations.append(reused)
        rows.extend(confirmations)
        all_clean = all(
            row["outcome"] == "clean_complete_schema_valid_entailment_pass" for row in confirmations
        )
        stable_hashes = all(
            len(
                {
                    row.get("response_content_hash")
                    for row in confirmations
                    if row.get("role") == role
                }
            )
            == 1
            for role in PLAIN_LANGUAGE_PROOF_REQUESTS
        )
        if all_clean and stable_hashes:
            winning_row = candidate
            winning_confirmations = confirmations
            break

    result_journal_path = repo_root / _PROOF_CAPTURE_JOURNAL_DIR / "characterization.jsonl"
    if winning_row is None:
        summary = {
            "schema_version": "policyos.layer3.gy.n10.compiler_characterization_summary.v1",
            "event": "compiler_characterization_completed",
            "status": "fail",
            "issues": [{"code": "compiler_model_conformance_exhausted"}],
            "matrix_probe_count": len(COMPILER_CHARACTERIZATION_MATRIX),
            "rows": rows,
            "winning_config": None,
        }
        _append_jsonl(result_journal_path, summary)
        return summary

    observed_max = max(int(row.get("completion_tokens") or 0) for row in winning_confirmations)
    summary = {
        "schema_version": "policyos.layer3.gy.n10.compiler_characterization_summary.v1",
        "event": "compiler_characterization_completed",
        "status": "pass",
        "issues": [],
        "matrix_probe_count": len(COMPILER_CHARACTERIZATION_MATRIX),
        "rows": rows,
        "winning_config": {
            "probe_id": winning_row["probe_id"],
            "model_id": winning_row["model_id"],
            "prompt_variant": winning_row["prompt_variant"],
            "request_parameters": winning_row["request_parameters"],
            "observed_max_completion_tokens": observed_max,
            "confirmation_roles": list(PLAIN_LANGUAGE_PROOF_REQUESTS),
            "confirmation_repetitions": int(
                matrix_by_probe_id[str(winning_row["probe_id"])].get("confirmation_repetitions")
                or 1
            ),
        },
    }
    _append_jsonl(result_journal_path, summary)
    return summary


def _completed_structured_conformance_probes(
    repo_root: Path,
) -> dict[str, dict[str, Any]]:
    """Load restart-safe full-schema compiler probe rows."""

    path = repo_root / _PROOF_CAPTURE_JOURNAL_DIR / "structured_conformance.jsonl"
    if not path.is_file():
        return {}
    completed: dict[str, dict[str, Any]] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        if not raw_line.strip():
            continue
        try:
            row = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            raise UniversalityContractError(
                "compiler_structured_conformance_journal_invalid"
            ) from exc
        if not isinstance(row, Mapping) or row.get("event") != (
            "compiler_characterization_probe_completed"
        ):
            continue
        probe_id = str(row.get("probe_id") or "")
        if not probe_id:
            raise UniversalityContractError("compiler_structured_conformance_probe_id_missing")
        completed[probe_id] = dict(row)
    return completed


async def _characterize_structured_compiler_conformance(
    repo_root: Path,
) -> dict[str, Any]:
    """Prove full-schema compiler conformance across roles, seeds, and repetitions."""

    model_id = "moonshotai/Kimi-K2.6"
    prompt_variant = "source_semantics_non_strengthening_v1"
    modes = (
        "response_format_json_schema_with_tool",
        "provider_tool_schema",
    )
    seeds = (0, 1, 42)
    repetitions = (1, 2)
    completed = _completed_structured_conformance_probes(repo_root)
    rows: list[dict[str, Any]] = []
    row_ids: set[str] = set()

    async def _ensure(
        *,
        mode: str,
        role: str,
        seed: int,
        repetition: int,
    ) -> dict[str, Any]:
        probe_id = _structured_conformance_probe_id(
            mode=mode,
            role=role,
            seed=seed,
            repetition=repetition,
        )
        request_parameters = {"max_tokens": 8192, "seed": seed}
        prior = completed.get(probe_id)
        if prior is not None:
            if (
                prior.get("model_id") != model_id
                or prior.get("prompt_variant") != prompt_variant
                or prior.get("provider_schema_mode") != mode
                or _mapping(prior.get("request_parameters")) != request_parameters
            ):
                raise UniversalityContractError(
                    f"compiler_structured_conformance_identity_drift:{probe_id}"
                )
            row = dict(prior)
        else:
            row = await _characterize_compiler_probe(
                repo_root,
                probe_id=probe_id,
                phase="structured_stability",
                role=role,
                model_id=model_id,
                prompt_variant=prompt_variant,
                system_suffix=_characterization_system_suffix(prompt_variant),
                request_parameters=request_parameters,
                provider_schema_mode=mode,
            )
            completed[probe_id] = row
        if probe_id not in row_ids:
            rows.append(row)
            row_ids.add(probe_id)
        return row

    pruned_modes: dict[str, str] = {}
    active_modes: list[str] = []
    for mode in modes:
        canary = await _ensure(
            mode=mode,
            role="unseen",
            seed=1,
            repetition=1,
        )
        error_message = str(canary.get("error_message") or "")
        deterministic_refusal = canary.get("error_code") == (
            "compiler_structured_output_degraded"
        ) or error_message.startswith("Gateway request failed (400)")
        if deterministic_refusal:
            pruned_modes[mode] = str(canary.get("error_code") or "provider_request_refused")
            continue
        active_modes.append(mode)
        for role in PLAIN_LANGUAGE_PROOF_REQUESTS:
            for seed in seeds:
                for repetition in repetitions:
                    await _ensure(
                        mode=mode,
                        role=role,
                        seed=seed,
                        repetition=repetition,
                    )

    qualified: dict[tuple[str, str], bool] = {}
    for mode in active_modes:
        for role in PLAIN_LANGUAGE_PROOF_REQUESTS:
            denominator = [
                row
                for row in rows
                if row.get("provider_schema_mode") == mode and row.get("role") == role
            ]
            all_clean = len(denominator) == len(seeds) * len(repetitions) and all(
                row.get("outcome") == "clean_complete_schema_valid_entailment_pass"
                for row in denominator
            )
            stable_per_seed = all(
                len(
                    {
                        row.get("response_content_hash")
                        for row in denominator
                        if int(_mapping(row.get("request_parameters")).get("seed", -1)) == seed
                    }
                )
                == 1
                for seed in seeds
            )
            qualified[(mode, role)] = all_clean and stable_per_seed

    universal_mode = next(
        (
            mode
            for mode in modes
            if all(qualified.get((mode, role)) is True for role in PLAIN_LANGUAGE_PROOF_REQUESTS)
        ),
        None,
    )
    if universal_mode is not None:
        role_modes = dict.fromkeys(
            PLAIN_LANGUAGE_PROOF_REQUESTS,
            universal_mode,
        )
        selection_scope = "universal"
    else:
        role_modes = {}
        for role in PLAIN_LANGUAGE_PROOF_REQUESTS:
            for mode in modes:
                if qualified.get((mode, role)) is True:
                    role_modes[role] = mode
                    break
        selection_scope = "per_role"
    passed = len(role_modes) == len(PLAIN_LANGUAGE_PROOF_REQUESTS)
    selected_rows = [
        row
        for row in rows
        if role_modes.get(str(row.get("role"))) == row.get("provider_schema_mode")
    ]
    summary = {
        "schema_version": ("policyos.layer3.gy.n10.structured_conformance_summary.v1"),
        "event": "compiler_structured_conformance_completed",
        "status": "pass" if passed else "fail",
        "issues": ([] if passed else [{"code": "compiler_model_conformance_exhausted"}]),
        "rows": rows,
        "pruned_modes": pruned_modes,
        "winning_config": (
            {
                "model_id": model_id,
                "mode": universal_mode,
                "role_modes": role_modes,
                "selection_scope": selection_scope,
                "seeds": list(seeds),
                "confirmation_repetitions": len(repetitions),
                "observed_max_completion_tokens": max(
                    (int(row.get("completion_tokens") or 0) for row in selected_rows),
                    default=0,
                ),
            }
            if passed
            else None
        ),
    }
    _append_jsonl(
        repo_root / _PROOF_CAPTURE_JOURNAL_DIR / "structured_conformance.jsonl",
        summary,
    )
    return summary


@contextlib.contextmanager
def _temporary_environment(values: Mapping[str, str]) -> Any:
    """Apply one serial capture envelope and restore the process exactly."""

    missing = object()
    previous: dict[str, object] = {str(key): os.environ.get(str(key), missing) for key in values}
    try:
        os.environ.update({str(key): str(value) for key, value in values.items()})
        yield
    finally:
        for key, value in previous.items():
            if value is missing:
                os.environ.pop(key, None)
            else:
                os.environ[key] = str(value)


def _proof_compiler_context(role: str) -> dict[str, object]:
    """Return stable caller authority/time context for one exact raw request."""

    jurisdictions = {
        "first_vertical": "UA",
        "education": "education_target_context",
        "unseen": "energy_heatwave_target_context",
    }
    return {
        "run_id": f"gy-n10-stage4-{role}",
        "job_id": f"gy-n10-stage4-{role}-plain-language",
        "tenant_id": "policyos_quality",
        "cell_id": f"depth-n-universality-{role}",
        "requested_authority_level": "research",
        "mandate": (
            "Produce candidate-only policy designs and enumerate unresolved evidence; "
            "do not assert legal, data, grounding, value, or promotion authority."
        ),
        "jurisdiction": jurisdictions[role],
        "as_of": "2026-07-14T00:00:00+00:00",
        "policy_time": "2026-07-14",
        "data_time": "2026-07-14",
    }


def _current_compiler_recording_header_issues(recording: Mapping[str, Any]) -> list[str]:
    role = recording.get("role")
    expected_context = (
        _proof_compiler_context(role)
        if isinstance(role, str) and role in PLAIN_LANGUAGE_PROOF_REQUESTS
        else None
    )
    return _current_depth_candidate.current_compiler_recording_header_issues(
        recording,
        expected_requests=PLAIN_LANGUAGE_PROOF_REQUESTS,
        expected_context=expected_context,
    )


def _current_compiler_recording_issues(recording: Mapping[str, Any], *, role: str) -> list[str]:
    expected_context = (
        _proof_compiler_context(role) if role in PLAIN_LANGUAGE_PROOF_REQUESTS else None
    )
    return _current_depth_candidate.current_compiler_recording_issues(
        recording,
        role=role,
        expected_requests=PLAIN_LANGUAGE_PROOF_REQUESTS,
        expected_context=expected_context,
    )


def current_depth_candidate_admission_issues(
    payload: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Statically admit only complete, current, verification-only Depth-N candidates."""

    return _current_depth_candidate.current_depth_candidate_admission_issues(
        payload,
        compiler_issues=lambda compiler, role: _current_compiler_recording_issues(
            compiler, role=role
        ),
    )


def _effective_compiler_model_plan(
    model_plan: Sequence[str] | None,
) -> tuple[str, ...]:
    try:
        return _current_depth_candidate.effective_compiler_model_plan(
            model_plan,
            default=PROOF_COMPILER_MODEL_PLAN,
        )
    except ValueError as exc:
        raise UniversalityContractError(str(exc)) from exc


async def _capture_compiler_recording(
    *,
    role: str,
    raw_request: str,
    model_id: str,
    gateway: _RecordingGateway,
    span_gateway: object,
) -> tuple[object, dict[str, Any]]:
    """Capture and immediately validate one real plain-language compiler response."""

    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.http.services.control.nl_pipeline import (
        build_design_problem_from_nl_request,
    )

    start = len(gateway.calls)
    span_calls = getattr(span_gateway, "calls", None)
    if not isinstance(span_calls, list):
        raise UniversalityContractError("span_support_recording_surface_missing")
    span_start = len(span_calls)
    context = _proof_compiler_context(role)
    problem = await build_design_problem_from_nl_request(
        nl_request=raw_request,
        context=context,
        model_name=model_id,
        gateway_client=gateway,
        span_support_client=span_gateway,
    )
    calls = copy.deepcopy(gateway.calls[start:])
    recorded_span_calls = copy.deepcopy(span_calls[span_start:])
    if not calls:
        raise UniversalityContractError("compiler_recording_denominator_empty")
    recording: dict[str, Any] = {
        "schema_version": _COMPILER_RECORDING_SCHEMA_VERSION,
        "recording_source": "live_gateway_canonical_design_problem_compiler",
        "role": role,
        "model_id": model_id,
        "model_ids": list(gateway.model_ids),
        "span_model_id": str(getattr(span_gateway, "model_id", model_id)),
        "raw_request": raw_request,
        "raw_request_content_hash": gy_content_hash({"raw_request": raw_request}),
        "context": context,
        "context_content_hash": _semantic_hash({"context": context}),
        "design_problem_ref": gy_content_hash(problem.model_dump(mode="json")),
        "calls": calls,
        "span_calls": recorded_span_calls,
    }
    recording["recording_content_hash"] = _semantic_hash(recording)
    replayed = await _replay_compiler_recording(recording)
    if replayed != problem:
        raise UniversalityContractError("compiler_recording_replay_drift")
    return problem, recording


async def _replay_compiler_recording(recording: Mapping[str, Any]) -> object:
    """Re-run the real compiler owner over one content-addressed response set."""

    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.http.services.control.nl_pipeline import (
        build_design_problem_from_nl_request,
    )

    stable_recording = {
        key: value for key, value in recording.items() if key != "recording_content_hash"
    }
    if recording.get("recording_content_hash") != _semantic_hash(stable_recording):
        raise UniversalityContractError("compiler_recording_content_hash_mismatch")
    schema_version = recording.get("schema_version")
    if schema_version == _COMPILER_RECORDING_SCHEMA_VERSION:
        header_issues = _current_compiler_recording_header_issues(recording)
        if header_issues:
            raise UniversalityContractError(
                "compiler_recording_current_binding_invalid:" + ",".join(header_issues)
            )
    elif schema_version != _LEGACY_COMPILER_RECORDING_SCHEMA_VERSION:
        raise UniversalityContractError("compiler_recording_schema_mismatch")
    replay = _ReplayGateway(recording)
    span_replay = _ReplayGateway(
        {
            "schema_version": schema_version,
            "model_ids": [str(recording.get("span_model_id") or "")],
            "calls": _mappings(recording.get("span_calls")),
        }
    )
    problem = await build_design_problem_from_nl_request(
        nl_request=str(recording.get("raw_request") or ""),
        context=_mapping(recording.get("context")),
        model_name=str(recording.get("model_id") or ""),
        gateway_client=replay,
        span_support_client=span_replay,
    )
    replay.assert_exhausted()
    span_replay.assert_exhausted()
    observed_ref = gy_content_hash(problem.model_dump(mode="json"))
    if observed_ref != recording.get("design_problem_ref"):
        raise UniversalityContractError("compiler_recording_problem_binding_drift")
    return problem


def _cycle_context_for_problem(
    repo_root: Path,
    *,
    problem: object,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> object | None:
    """Resolve owner evidence for one world without role or domain-label trust."""

    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.cycle_substrate import (
        CycleSubstrateContext,
        build_cycle_substrate_context,
        resolve_cycle_substrate_context_for_world,
    )
    from polisyos.runtime.quality.design_problem import DesignProblem
    from polisyos.runtime.quality.intervention_substrate import (
        load_l6_intervention_substrate,
        production_composed_world_model_record,
    )
    from polisyos.runtime.quality.substrate_registry import (
        build_substrate_registry_from_existing_catalogs,
    )
    from polisyos.runtime.quality.world_model_record import WorldModelRecordError
    from tools.quality.validation import check_layer3_gy_second_domain_pack as n10a

    code_root = Path(repo_root).resolve()
    source_root = (
        source_context.require_source_owner_root(code_root)
        if source_context is not None
        else code_root
    )
    resolved_problem = DesignProblem.model_validate(problem)
    problem_ref = gy_content_hash(resolved_problem.model_dump(mode="json"))
    contexts: list[CycleSubstrateContext] = []
    second_domain_bundle = n10a._load_frozen_bundle(code_root)
    if n10a.second_domain_pack_supports_design_problem(
        second_domain_bundle,
        resolved_problem,
    ):
        contexts.append(
            n10a._build_frozen_cycle_substrate_context(
                code_root,
                bundle=second_domain_bundle,
                design_problem=resolved_problem,
                source_context=source_context,
            )
        )
    if source_context is not None:
        source_context.require_source_owner_root(code_root)
    registry = build_substrate_registry_from_existing_catalogs(
        code_root,
        source_owner_root=source_root if source_context is not None else None,
    )
    installed_world = installed_universality_world_model(code_root)
    if installed_world is not None:
        world = installed_world
    elif source_context is None:
        world = production_composed_world_model_record(code_root)
    else:
        source_context.require_source_owner_root(code_root)
        world = production_composed_world_model_record(
            code_root,
            workspace_dir=source_context.workspace_root,
            production_data_root=source_root,
        )
    if registry.content_hash != world.substrate_registry_ref.content_hash:
        raise UniversalityContractError("first_vertical_registry_wmr_mismatch")
    if world.region_or_jurisdiction == resolved_problem.jurisdiction_time.region:
        selected_hashes = tuple(
            entry.entry_content_hash for entry in world.substrate_registry_ref.resolved_entries
        )
        if source_context is not None:
            source_context.require_source_owner_root(code_root)
        intervention_substrate = load_l6_intervention_substrate(
            code_root,
            source_owner_root=source_root if source_context is not None else None,
        )
        substrate_input_hash = gy_content_hash(
            {
                "schema_version": "policyos.layer3.gy.n10.world_context.v1",
                "design_problem_ref": problem_ref,
                "substrate_registry_content_hash": registry.content_hash,
                "world_model_record_content_hash": world.content_hash,
                "intervention_substrate_content_hash": (intervention_substrate.content_hash),
                "selected_registry_entry_hashes": list(selected_hashes),
            }
        )
        contexts.append(
            build_cycle_substrate_context(
                design_problem_ref=problem_ref,
                domain=resolved_problem.domain,
                substrate_registry=registry,
                selected_registry_entry_hashes=selected_hashes,
                world_model_record=world,
                intervention_substrate=intervention_substrate,
                candidate_levers=(),
                transport_context=None,
                source_pack_content_hash=None,
                substrate_input_content_hash=substrate_input_hash,
            )
        )
    try:
        return resolve_cycle_substrate_context_for_world(
            tuple(contexts),
            design_problem_ref=problem_ref,
            region_or_jurisdiction=resolved_problem.jurisdiction_time.region,
        )
    except WorldModelRecordError as exc:
        if exc.code == "cycle_substrate_context_unresolved":
            return None
        raise UniversalityContractError(exc.code) from exc


def _n4_responses_from_journal(path: Path) -> list[dict[str, Any]]:
    """Project the local call journal into path-independent N4 replay evidence."""

    from polisyos.pdc import gy_content_hash

    rows: list[dict[str, Any]] = []
    if not path.is_file():
        raise UniversalityContractError("proof_n4_call_journal_missing")
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        payload = json.loads(line)
        if not isinstance(payload, Mapping):
            raise UniversalityContractError("proof_n4_call_journal_row_invalid")
        raw = str(payload.get("raw_llm_response") or "")
        row = {
            "call_index": int(payload.get("call_index") or 0),
            "role": str(payload.get("role_hint") or "") or "unknown",
            "role_hint": payload.get("role_hint"),
            "status": str(payload.get("status") or "success"),
            "model_id": str(payload.get("model_id") or PROOF_MODEL_ID),
            "provider": payload.get("provider"),
            "prompt_hash": str(payload.get("prompt_hash") or ""),
            "raw_response": raw,
            "raw_llm_response": raw,
            "raw_response_hash": gy_content_hash(raw),
            "response_format": payload.get("response_format"),
            "usage": {
                "prompt_tokens": int(payload.get("prompt_tokens") or 0),
                "completion_tokens": int(payload.get("completion_tokens") or 0),
                "total_tokens": int(payload.get("total_tokens") or 0),
            },
            "error": {
                "type": payload.get("error_type"),
                "message": payload.get("error_message"),
                "status": payload.get("error_status"),
                "code": payload.get("error_code"),
                "retry_after_s": payload.get("retry_after_s"),
            },
        }
        rows.append(row)
    if not rows:
        raise UniversalityContractError("proof_n4_call_journal_empty")
    return rows


_HISTORICAL_N4_PROJECTION_REBIND_SCHEMA_VERSION = (
    "policyos.layer3.gy.n10.n4_projection_rebind_receipt.v1"
)
_HISTORICAL_N4_CONTEXT_REBIND_SCHEMA_VERSION = "policyos.layer3.gy.n10.n4_context_rebind_receipt.v1"
_HISTORICAL_N4_SEMANTIC_READDRESS_SCHEMA_VERSION = (
    "policyos.layer3.gy.n10.n4_owner_supersession_receipt.v1"
)
_HISTORICAL_N4_PROJECTION_REBIND_FIELD_PATTERN = re.compile(
    r"^grounding_dispositions\[\d+\]\."
    r"(?:bridge_missing_records\[\d+\]\.(?:content_hash|record_id)|"
    r"certificate_chain\.(?:"
    r"cg1_certificate_id|cg1_content_hash|"
    r"cg2_certificate_id|cg2_content_hash|"
    r"cg3_certificate_id|cg3_content_hash|"
    r"cg5_action_certificate_id|cg5_action_content_hash|"
    r"cg5_ticket_hash|cg5_ticket_id))$"
)
_HISTORICAL_N4_CONTEXT_REBIND_FIELD_PATTERN = re.compile(
    r"^(?:exact_call_prompt_hashes\[\d+\]|"
    r"lever_space_prompt_slice_content_hash|"
    r"grounding_dispositions\[\d+\]\.lever_resolution\."
    r"(?:content_hash|context_binding_hash|substrate_input_content_hash))$"
)
_HISTORICAL_N4_ATOM_READDRESS_FIELD_PATTERN = re.compile(
    r"^grounding_dispositions\[\d+\]\.(?:identified_atom_id|"
    r"rejected_cause\.(?:cg1_critical_contradictions|cg2_open_obligations)"
    r"(?:\.length|\[\d+\]))$"
)


def _wmr_id(content_hash: str) -> str:
    """Return the content-addressed WMR identifier for one full hash."""

    if not re.fullmatch(r"sha256:[0-9a-f]{64}", content_hash):
        raise UniversalityContractError("proof_n4_wmr_reissue_hash_invalid")
    return "world_model_record_" + content_hash.removeprefix("sha256:")[:16]


def _atom_binding_payload(atom: object) -> dict[str, Any]:
    """Project and recompute the CG0 preimage used by one selected atom."""

    from polisyos.runtime.quality.grounding_relation import (
        GroundingCandidateAtom,
        grounding_candidate_semantic_sort_key,
    )

    candidate = GroundingCandidateAtom.model_validate(atom)
    signature = candidate.signature.model_dump(mode="json")
    edge_scope = sorted(candidate.edge_scope)
    atom_content_hash = gy_content_hash({"edge_scope": edge_scope, "signature": signature})
    expected_id = "cg0_atom_" + atom_content_hash.removeprefix("sha256:")[:16]
    if candidate.atom_id != expected_id:
        raise UniversalityContractError("proof_n4_atom_readdress_current_preimage_mismatch")
    return {
        "atom_id": candidate.atom_id,
        "atom_content_hash": atom_content_hash,
        "edge_scope": edge_scope,
        "semantic_sort_key": grounding_candidate_semantic_sort_key(candidate),
        "signature": signature,
    }


def _historical_atom_binding(
    current_binding: Mapping[str, Any],
    *,
    historical_wmr_content_hash: str,
    reissued_wmr_content_hash: str,
) -> dict[str, Any]:
    """Recompute one historical CG0 preimage by replacing only WMR identity."""

    from polisyos.runtime.quality.grounding_relation import (
        GroundingCandidateAtom,
        grounding_candidate_semantic_sort_key,
    )

    signature = copy.deepcopy(_mapping(current_binding.get("signature")))
    if signature.get("wm_version") != reissued_wmr_content_hash:
        raise UniversalityContractError("proof_n4_atom_readdress_current_wmr_mismatch")
    historical_wmr_id = _wmr_id(historical_wmr_content_hash)
    reissued_wmr_id = _wmr_id(reissued_wmr_content_hash)
    signature["wm_version"] = historical_wmr_content_hash
    signature["evidence"] = [
        str(item).replace(reissued_wmr_id, historical_wmr_id)
        for item in _strings(signature.get("evidence"))
    ]
    edge_scope = [
        str(item).replace(reissued_wmr_id, historical_wmr_id)
        for item in _strings(current_binding.get("edge_scope"))
    ]
    if reissued_wmr_id not in "\n".join(
        [
            *[str(item) for item in _strings(current_binding.get("edge_scope"))],
            *[
                str(item)
                for item in _strings(_mapping(current_binding.get("signature")).get("evidence"))
            ],
        ]
    ):
        raise UniversalityContractError("proof_n4_atom_readdress_wmr_edge_binding_missing")
    atom_content_hash = gy_content_hash({"edge_scope": sorted(edge_scope), "signature": signature})
    atom_id = "cg0_atom_" + atom_content_hash.removeprefix("sha256:")[:16]
    candidate = GroundingCandidateAtom(
        atom_id=atom_id,
        signature=signature,
        edge_scope=tuple(edge_scope),
    )
    return {
        "atom_id": atom_id,
        "atom_content_hash": atom_content_hash,
        "edge_scope": sorted(edge_scope),
        "semantic_sort_key": grounding_candidate_semantic_sort_key(candidate),
        "signature": signature,
    }


def _build_n4_atom_readdress_witnesses(
    historical_projection: Mapping[str, Any],
    replayed_projection: Mapping[str, Any],
    *,
    current_atoms: Mapping[str, object],
    reissue_registry: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Build owner-derived old/new CG0 preimage witnesses for changed ids."""

    historical_rows = _mappings(historical_projection.get("grounding_dispositions"))
    replayed_rows = _mappings(replayed_projection.get("grounding_dispositions"))
    if len(historical_rows) != len(replayed_rows):
        raise UniversalityContractError("proof_n4_atom_readdress_denominator_mismatch")
    registry_rows = _mappings(reissue_registry.get("reissues"))
    if (
        reissue_registry.get("schema_version") != "policyos.layer3.gy.n10.wmr_reissue_registry.v1"
        or not registry_rows
    ):
        raise UniversalityContractError("proof_n4_atom_readdress_registry_invalid")
    registry_hash = _semantic_hash(reissue_registry)
    witnesses: list[dict[str, Any]] = []
    for index, (historical, replayed) in enumerate(
        zip(historical_rows, replayed_rows, strict=True)
    ):
        historical_id = str(historical.get("identified_atom_id") or "")
        reissued_id = str(replayed.get("identified_atom_id") or "")
        if historical_id == reissued_id:
            continue
        if historical.get("proposal_id") != replayed.get("proposal_id"):
            raise UniversalityContractError("proof_n4_atom_readdress_proposal_mismatch")
        current_atom = current_atoms.get(reissued_id)
        if current_atom is None:
            raise UniversalityContractError("proof_n4_atom_readdress_current_owner_missing")
        current_binding = _atom_binding_payload(current_atom)
        current_wmr = str(_mapping(current_binding.get("signature")).get("wm_version") or "")
        matching_registry_rows = [
            row for row in registry_rows if row.get("reissued_wmr_content_hash") == current_wmr
        ]
        if len(matching_registry_rows) != 1:
            raise UniversalityContractError("proof_n4_atom_readdress_registry_resolution_mismatch")
        registry_row = matching_registry_rows[0]
        historical_matches: list[dict[str, Any]] = []
        for candidate in current_atoms.values():
            candidate_binding = _atom_binding_payload(candidate)
            candidate_wmr = str(
                _mapping(candidate_binding.get("signature")).get("wm_version") or ""
            )
            if candidate_wmr != current_wmr:
                continue
            historical_candidate = _historical_atom_binding(
                candidate_binding,
                historical_wmr_content_hash=str(
                    registry_row.get("historical_wmr_content_hash") or ""
                ),
                reissued_wmr_content_hash=current_wmr,
            )
            if historical_candidate["atom_id"] == historical_id:
                historical_matches.append(historical_candidate)
        if len(historical_matches) != 1:
            raise UniversalityContractError("proof_n4_atom_readdress_historical_preimage_mismatch")
        historical_binding = historical_matches[0]
        semantic_equivalence = (
            historical_binding["semantic_sort_key"] == current_binding["semantic_sort_key"]
        )
        for disposition in (historical, replayed):
            cause = _mapping(disposition.get("rejected_cause"))
            critical = _strings(cause.get("cg1_critical_contradictions"))
            open_obligations = _strings(cause.get("cg2_open_obligations"))
            if (
                disposition.get("disposition") == "shadow_bound"
                or disposition.get("candidate_id")
                or disposition.get("shadow_atom_content_hash")
                or disposition.get("status") not in {None, "candidate_unverified"}
                or cause.get("cg2_decision") not in {None, "abstain"}
                or not critical
                or not open_obligations
            ):
                raise UniversalityContractError("proof_n4_atom_readdress_authority_growth")
        if not _mapping(historical.get("rejected_cause")) or not _mapping(
            replayed.get("rejected_cause")
        ):
            raise UniversalityContractError("proof_n4_atom_readdress_refusal_evidence_missing")
        witness: dict[str, Any] = {
            "disposition_index": index,
            "proposal_id": historical.get("proposal_id"),
            "historical_atom_binding": historical_binding,
            "reissued_atom_binding": current_binding,
            "semantic_equivalence": semantic_equivalence,
            "historical_critical_contradictions": _strings(
                _mapping(historical.get("rejected_cause")).get("cg1_critical_contradictions")
            ),
            "reissued_critical_contradictions": _strings(
                _mapping(replayed.get("rejected_cause")).get("cg1_critical_contradictions")
            ),
            "historical_cg2_open_obligations": _strings(
                _mapping(historical.get("rejected_cause")).get("cg2_open_obligations")
            ),
            "reissued_cg2_open_obligations": _strings(
                _mapping(replayed.get("rejected_cause")).get("cg2_open_obligations")
            ),
        }
        projection_semantic_equivalence = (
            semantic_equivalence
            and witness["historical_critical_contradictions"]
            == witness["reissued_critical_contradictions"]
            and witness["historical_cg2_open_obligations"]
            == witness["reissued_cg2_open_obligations"]
        )
        witness.update(
            {
                "projection_semantic_equivalence": (projection_semantic_equivalence),
                "authority_transition": (
                    "identity_only_readdress"
                    if projection_semantic_equivalence
                    else "refusal_preserved_owner_supersession"
                ),
                "reissue_registry_content_hash": registry_hash,
                "reissue_registry_row": copy.deepcopy(registry_row),
            }
        )
        witness["witness_content_hash"] = _semantic_hash(witness)
        witnesses.append(witness)
    if not witnesses:
        raise UniversalityContractError("proof_n4_atom_readdress_witness_missing")
    return witnesses


def _n4_atom_readdress_witness_issues(
    historical_projection: Mapping[str, Any],
    replayed_projection: Mapping[str, Any],
    *,
    witnesses: Sequence[Mapping[str, Any]],
    current_atoms: Mapping[str, object],
    reissue_registry: Mapping[str, Any],
) -> tuple[str, ...]:
    """Recompute every historical/current preimage and causal semantic key."""

    issues: list[str] = []
    try:
        expected = _build_n4_atom_readdress_witnesses(
            historical_projection,
            replayed_projection,
            current_atoms=current_atoms,
            reissue_registry=reissue_registry,
        )
    except UniversalityContractError as exc:
        issues.append(str(exc).partition(":")[0])
        expected = []
    supplied = [copy.deepcopy(dict(item)) for item in witnesses]
    for witness in supplied:
        stable = {key: value for key, value in witness.items() if key != "witness_content_hash"}
        if witness.get("witness_content_hash") != _semantic_hash(stable):
            issues.append("proof_n4_atom_readdress_witness_hash_mismatch")
        historical_binding = _mapping(witness.get("historical_atom_binding"))
        atom_hash = gy_content_hash(
            {
                "edge_scope": sorted(_strings(historical_binding.get("edge_scope"))),
                "signature": _mapping(historical_binding.get("signature")),
            }
        )
        atom_id = "cg0_atom_" + atom_hash.removeprefix("sha256:")[:16]
        if (
            historical_binding.get("atom_content_hash") != atom_hash
            or historical_binding.get("atom_id") != atom_id
        ):
            issues.append("proof_n4_atom_readdress_historical_preimage_mismatch")
    if supplied != expected:
        issues.append("proof_n4_atom_readdress_owner_recomputation_mismatch")
    return tuple(sorted(set(issues)))


def _load_wmr_reissue_registry(repo_root: Path) -> dict[str, Any]:
    """Load the data-declared historical/current WMR owner mapping."""

    path = repo_root / WMR_REISSUE_REGISTRY_PATH
    if not path.is_file():
        raise UniversalityContractError("proof_n4_atom_readdress_registry_missing")
    with path.open("rb") as handle:
        payload = tomllib.load(handle)
    if payload.get(
        "schema_version"
    ) != "policyos.layer3.gy.n10.wmr_reissue_registry.v1" or not _mappings(payload.get("reissues")):
        raise UniversalityContractError("proof_n4_atom_readdress_registry_invalid")
    return copy.deepcopy(payload)


@functools.lru_cache(maxsize=2)
def _current_cg0_atoms_for_readdress(
    repo_root_text: str,
) -> tuple[object, ...]:
    """Resolve current CG0 atoms once for all cached capstone replays."""

    from polisyos.runtime.quality.credal_reference import build_credal_reference
    from polisyos.runtime.quality.grounding_relation import GroundingRelationEngine

    reference = build_credal_reference(Path(repo_root_text))
    return tuple(GroundingRelationEngine(reference).reference_atoms)


def _current_cg0_atom_map(repo_root: Path) -> dict[str, object]:
    """Return current owner atoms keyed by their recomputed content ids."""

    atoms = _current_cg0_atoms_for_readdress(repo_root.resolve().as_posix())
    return {str(getattr(atom, "atom_id", "")): atom for atom in atoms}


def _n4_projection_rebind_path_allowed(
    path: str,
    *,
    context_rebind: bool,
    semantic_readdress: bool = False,
) -> bool:
    """Return whether one projection leaf is a declared content identity."""

    return (
        _HISTORICAL_N4_PROJECTION_REBIND_FIELD_PATTERN.fullmatch(path) is not None
        or (
            context_rebind
            and _HISTORICAL_N4_CONTEXT_REBIND_FIELD_PATTERN.fullmatch(path) is not None
        )
        or (
            semantic_readdress
            and _HISTORICAL_N4_ATOM_READDRESS_FIELD_PATTERN.fullmatch(path) is not None
        )
    )


def _projection_diff_paths(
    frozen: object,
    replayed: object,
    *,
    path: str = "",
) -> tuple[str, ...]:
    """Return every leaf path that differs between two owner projections."""

    if type(frozen) is not type(replayed):
        return (path or "$",)
    if isinstance(frozen, Mapping) and isinstance(replayed, Mapping):
        paths: list[str] = []
        for key in sorted(set(frozen) | set(replayed)):
            child = f"{path}.{key}" if path else str(key)
            if key not in frozen or key not in replayed:
                paths.append(child)
                continue
            paths.extend(
                _projection_diff_paths(
                    frozen[key],
                    replayed[key],
                    path=child,
                )
            )
        return tuple(paths)
    if isinstance(frozen, list) and isinstance(replayed, list):
        if len(frozen) != len(replayed):
            return (f"{path}.length",)
        paths = []
        for index, (frozen_item, replayed_item) in enumerate(zip(frozen, replayed, strict=True)):
            paths.extend(
                _projection_diff_paths(
                    frozen_item,
                    replayed_item,
                    path=f"{path}[{index}]",
                )
            )
        return tuple(paths)
    return () if frozen == replayed else (path or "$",)


_CONTEXT_REBIND_IDENTITY_FIELD_PATTERN = re.compile(
    r"(?:^|\.)(?:content_hash|[a-z0-9_]+_content_hash|"
    r"cycle_substrate_context_ref|recursive_run_content_hash|"
    r"generation_cycle_run_id|acquisition_id|calibration_feedback_ref|"
    r"compiled_requirement_ref|evidence_ref|gap_id|grounding_report_ref|"
    r"producer_output_ref|report_ref|requirement_gap_id|"
    r"requirement_gap_ref|runtime_event_ref|generated_at)$|"
    r"(?:^|\.)(?:cgf_certificate_refs|evidence_refs|mandatory_gate_refs|"
    r"scenario_requirement_refs)\[\d+\]$"
)
_HISTORICAL_CONTEXT_REBIND_SCHEMA_VERSION = "policyos.layer3.gy.n10.context_rebind_receipt.v1"
_AUTHORITY_SOURCE_MIGRATION_SCHEMA_VERSION = (
    "policyos.layer3.gy.n10.authority_source_migration_receipt.v1"
)
_AUTHORITY_SOURCE_MIGRATION_REASON = "ambient_canonical_repo_to_isolated_verification"
_AUTHORITY_SOURCE_MIGRATION_FIELDS = frozenset(
    {
        "stage_trace.promotion.authority_scope",
        "stage_trace.promotion.authority_provenance",
        "stage_trace.promotion.reason",
        "stage_trace.promotion.receipt_count",
        "stage_trace.promotion.all_receipts_non_consumer",
    }
)


def _authority_source_predicate_provenance() -> list[dict[str, object]]:
    """Return the exhaustive admission labels for the migration gate."""

    return [
        {
            "predicate": "prior_receipt_chain_valid",
            "provenance": "recomputed",
            "decisive": True,
            "disposition": "accepted",
        },
        {
            "predicate": "historical_ambient_authority_state",
            "provenance": "not_established",
            "decisive": False,
            "disposition": "superseded",
        },
        {
            "predicate": "compiler_n4_context_bytes_unchanged",
            "provenance": "recomputed",
            "decisive": True,
            "disposition": "accepted",
        },
        {
            "predicate": "migration_changed_path_allowlist",
            "provenance": "recomputed",
            "decisive": True,
            "disposition": "accepted",
        },
        {
            "predicate": "isolated_verification_authority_source",
            "provenance": "recomputed",
            "decisive": True,
            "disposition": "accepted",
        },
    ]


def _context_rebind_semantic_diff_paths(
    historical: Mapping[str, Any],
    replayed: Mapping[str, Any],
) -> tuple[str, ...]:
    """Return context-replay changes that are not content identities."""

    return tuple(
        path
        for path in _projection_diff_paths(historical, replayed)
        if _CONTEXT_REBIND_IDENTITY_FIELD_PATTERN.search(path) is None
    )


def _context_rebind_stable_projection(
    value: object,
    *,
    path: str = "",
) -> object:
    """Replace content identities while preserving every semantic field."""

    if isinstance(value, Mapping):
        return {
            key: _context_rebind_stable_projection(
                child,
                path=f"{path}.{key}" if path else str(key),
            )
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [
            _context_rebind_stable_projection(
                child,
                path=f"{path}[{index}]",
            )
            for index, child in enumerate(value)
        ]
    if _CONTEXT_REBIND_IDENTITY_FIELD_PATTERN.search(path) is not None:
        return "<content-identity>"
    return copy.deepcopy(value)


def _build_historical_context_rebind_receipt(
    recording: Mapping[str, Any],
    *,
    historical_domain_run: Mapping[str, Any],
    replayed_domain_run: Mapping[str, Any],
    replayed_context_content_hash: str,
    replayed_compiled_run_content_hash: str,
    replayed_n4_recording_content_hash: str,
) -> dict[str, Any]:
    """Bind one append-only identity-rebase link to the prior proof chain."""

    changed_paths = _projection_diff_paths(
        historical_domain_run,
        replayed_domain_run,
    )
    semantic_paths = _context_rebind_semantic_diff_paths(
        historical_domain_run,
        replayed_domain_run,
    )
    historical_context_hash = str(recording.get("cycle_substrate_context_content_hash") or "")
    if semantic_paths:
        raise UniversalityContractError(
            "domain_run_context_rebind_semantic_drift:" + ",".join(semantic_paths)
        )
    if (
        not changed_paths
        or not historical_context_hash
        or historical_context_hash == replayed_context_content_hash
    ):
        raise UniversalityContractError("domain_run_context_rebind_semantic_drift")
    compiler_recording = _mapping(recording.get("compiler_recording"))
    n4_recording = _mapping(recording.get("n4_recording"))
    prior_receipt = _mapping(recording.get("historical_context_rebind_receipt"))
    if prior_receipt:
        prior_issues = _historical_context_rebind_receipt_issues(
            recording,
            replayed_domain_run=historical_domain_run,
        )
        if prior_issues:
            raise UniversalityContractError(
                "domain_run_context_rebind_receipt_invalid:" + ",".join(prior_issues)
            )
    payload: dict[str, Any] = {
        "schema_version": _HISTORICAL_CONTEXT_REBIND_SCHEMA_VERSION,
        "eligible_issue_set": ["domain_run_context_binding_drift"],
        "historical_context_content_hash": historical_context_hash,
        "replayed_context_content_hash": replayed_context_content_hash,
        "historical_compiled_run_content_hash": recording.get("compiled_run_content_hash"),
        "replayed_compiled_run_content_hash": (replayed_compiled_run_content_hash),
        "compiler_recording_content_hash": compiler_recording.get("recording_content_hash"),
        "historical_n4_recording_content_hash": n4_recording.get("recording_content_hash"),
        "replayed_n4_recording_content_hash": (replayed_n4_recording_content_hash),
        "changed_identity_paths": list(changed_paths),
        "historical_route_projection": copy.deepcopy(dict(historical_domain_run)),
        "historical_route_projection_content_hash": _semantic_hash(
            _context_rebind_stable_projection(historical_domain_run)
        ),
        "replayed_route_projection_content_hash": _semantic_hash(
            _context_rebind_stable_projection(replayed_domain_run)
        ),
    }
    if prior_receipt:
        payload["prior_receipt"] = copy.deepcopy(prior_receipt)
    payload["receipt_content_hash"] = _semantic_hash(payload)
    return payload


def _historical_context_rebind_receipt_issues(
    recording: Mapping[str, Any],
    *,
    replayed_domain_run: Mapping[str, Any],
) -> tuple[str, ...]:
    """Recompute the append-only context-rebind chain from current evidence."""

    receipt = _mapping(recording.get("historical_context_rebind_receipt"))
    if not receipt:
        return ("domain_run_context_rebind_receipt_missing",)
    compiler_recording = _mapping(recording.get("compiler_recording"))
    n4_recording = _mapping(recording.get("n4_recording"))
    issues = list(
        _historical_context_rebind_chain_issues(
            receipt,
            replayed_domain_run=replayed_domain_run,
            compiler_recording_content_hash=compiler_recording.get("recording_content_hash"),
            replayed_n4_recording_content_hash=n4_recording.get("recording_content_hash"),
            replayed_context_content_hash=recording.get("cycle_substrate_context_content_hash"),
            replayed_compiled_run_content_hash=recording.get("compiled_run_content_hash"),
        )
    )
    historical_n4_hash = _recompute_historical_n4_recording_content_hash(n4_recording)
    if (
        historical_n4_hash is not None
        and receipt.get("historical_n4_recording_content_hash") != historical_n4_hash
    ):
        issues.append("domain_run_context_rebind_historical_n4_drift")
    return tuple(sorted(set(issues)))


def _historical_context_rebind_chain_issues(
    receipt: Mapping[str, Any],
    *,
    replayed_domain_run: Mapping[str, Any],
    compiler_recording_content_hash: object,
    replayed_n4_recording_content_hash: object,
    replayed_context_content_hash: object,
    replayed_compiled_run_content_hash: object,
) -> tuple[str, ...]:
    """Verify one receipt link and every recursively bound predecessor."""

    issues: list[str] = []
    stable_receipt = {key: value for key, value in receipt.items() if key != "receipt_content_hash"}
    if receipt.get("receipt_content_hash") != _semantic_hash(stable_receipt):
        issues.append("domain_run_context_rebind_receipt_hash_mismatch")
    if receipt.get("schema_version") != _HISTORICAL_CONTEXT_REBIND_SCHEMA_VERSION:
        issues.append("domain_run_context_rebind_receipt_schema_mismatch")
    if receipt.get("eligible_issue_set") != ["domain_run_context_binding_drift"]:
        issues.append("domain_run_context_rebind_issue_set_mismatch")

    historical_projection = _mapping(receipt.get("historical_route_projection"))
    if receipt.get("historical_route_projection_content_hash") != _semantic_hash(
        _context_rebind_stable_projection(historical_projection)
    ):
        issues.append("domain_run_historical_route_projection_hash_mismatch")
    if receipt.get("replayed_route_projection_content_hash") != _semantic_hash(
        _context_rebind_stable_projection(replayed_domain_run)
    ):
        issues.append("domain_run_replayed_route_projection_hash_mismatch")
    changed_paths = _projection_diff_paths(
        historical_projection,
        replayed_domain_run,
    )
    if not changed_paths or list(changed_paths) != receipt.get("changed_identity_paths"):
        issues.append("domain_run_context_rebind_changed_paths_mismatch")
    if _context_rebind_semantic_diff_paths(
        historical_projection,
        replayed_domain_run,
    ):
        issues.append("domain_run_context_rebind_semantic_drift")
    if receipt.get("compiler_recording_content_hash") != compiler_recording_content_hash:
        issues.append("domain_run_context_rebind_compiler_binding_drift")
    if receipt.get("replayed_n4_recording_content_hash") != replayed_n4_recording_content_hash:
        issues.append("domain_run_context_rebind_n4_binding_drift")
    if receipt.get("replayed_context_content_hash") != replayed_context_content_hash:
        issues.append("domain_run_context_rebind_current_context_drift")
    if receipt.get("replayed_compiled_run_content_hash") != replayed_compiled_run_content_hash:
        issues.append("domain_run_context_rebind_compiled_binding_drift")
    if (
        not receipt.get("historical_context_content_hash")
        or receipt.get("historical_context_content_hash") == replayed_context_content_hash
    ):
        issues.append("domain_run_context_rebind_not_historical")
    prior_receipt = _mapping(receipt.get("prior_receipt"))
    if prior_receipt:
        issues.extend(
            _historical_context_rebind_chain_issues(
                prior_receipt,
                replayed_domain_run=historical_projection,
                compiler_recording_content_hash=(compiler_recording_content_hash),
                replayed_n4_recording_content_hash=receipt.get(
                    "historical_n4_recording_content_hash"
                ),
                replayed_context_content_hash=receipt.get("historical_context_content_hash"),
                replayed_compiled_run_content_hash=receipt.get(
                    "historical_compiled_run_content_hash"
                ),
            )
        )
    return tuple(sorted(set(issues)))


def _compiled_authority_source_projection(
    compiled_run: object,
) -> dict[str, Any]:
    """Project the authority-bearing fields from one compiled recursive run."""

    recursive_run = _mapping(_mapping(compiled_run).get("recursive_run"))
    promotions: list[dict[str, Any]] = []
    for node in _mappings(recursive_run.get("nodes")):
        promotion = _mapping(_mapping(node.get("cycle_run")).get("promotion_port"))
        receipts = _mappings(promotion.get("receipts"))
        promotions.append(
            _with_depth_promotion_summary_identity(
                {
                    "node_ref": node.get("node_ref"),
                    "status": promotion.get("status"),
                    "reason": promotion.get("reason"),
                    "receipt_count": len(receipts),
                    "authority_provenance": sorted(
                        {
                            str(
                                _mapping(receipt.get("confidence_ledger_projection")).get(
                                    "authority_provenance"
                                )
                                or "not_established"
                            )
                            for receipt in receipts
                        }
                    ),
                    "all_receipts_non_consumer": bool(receipts)
                    and all(receipt.get("consumer_promotable") is False for receipt in receipts),
                    "certified_candidate_ids": _strings(promotion.get("certified_candidate_ids")),
                },
                projection_scope="depth_n_compiled_verification_promotion_summary",
            )
        )
    return {
        "authority_scope": recursive_run.get("authority_scope"),
        "promotions": promotions,
    }


def _with_depth_promotion_summary_identity(
    payload: Mapping[str, Any],
    *,
    projection_scope: str,
) -> dict[str, Any]:
    del projection_scope
    return {str(key): copy.deepcopy(value) for key, value in payload.items()}


def _depth_verification_summary_shape_valid(value: Mapping[str, object]) -> bool:
    """Check summary integrity without granting comparison admission."""

    expected_key_sets = (
        {
            "all_receipts_non_consumer",
            "authority_provenance",
            "certified_candidate_ids",
            "node_ref",
            "reason",
            "receipt_count",
            "status",
        },
        {
            "all_receipts_non_consumer",
            "attempted",
            "authority_provenance",
            "authority_scope",
            "certified_candidate_ids",
            "owner",
            "reason",
            "receipt_count",
            "status",
        },
    )
    if set(value) not in expected_key_sets:
        return False
    receipt_count = value.get("receipt_count")
    if (
        not is_gy_declared_non_authority_block(value)
        or value.get("status") != "not_promoted"
        or value.get("reason") != "verification_n9_sequence_non_consumer"
        or type(receipt_count) is not int
        or receipt_count < 1
        or value.get("all_receipts_non_consumer") is not True
        or value.get("certified_candidate_ids") != []
    ):
        return False
    if "node_ref" in value:
        return bool(value.get("node_ref"))
    return bool(
        value.get("attempted") is True
        and value.get("authority_scope") == "contract_testing"
        and value.get("owner")
        == "polisyos.runtime.quality.promotion_sequence.CanonicalN9PromotionPort"
    )


def _controlled_authority_source_projection_issues(
    projection: Mapping[str, Any],
) -> tuple[str, ...]:
    """Return fail-closed issues for one isolated verification projection."""

    issues: list[str] = []
    if projection.get("authority_scope") != "contract_testing":
        issues.append("authority_source_scope_invalid")
    promotions = _mappings(projection.get("promotions"))
    if not promotions:
        issues.append("authority_source_promotions_missing")
    for index, promotion in enumerate(promotions):
        prefix = f"authority_source_promotion_{index}"
        receipt_count = promotion.get("receipt_count")
        if not _depth_verification_summary_shape_valid(promotion):
            issues.append(f"{prefix}_comparison_projection_invalid")
        if promotion.get("status") != "not_promoted":
            issues.append(f"{prefix}_status_invalid")
        if promotion.get("reason") != "verification_n9_sequence_non_consumer":
            issues.append(f"{prefix}_reason_invalid")
        if promotion.get("authority_provenance") != ["verification"]:
            issues.append(f"{prefix}_provenance_invalid")
        if type(receipt_count) is not int or receipt_count < 1:
            issues.append(f"{prefix}_receipt_count_invalid")
        if promotion.get("all_receipts_non_consumer") is not True:
            issues.append(f"{prefix}_consumer_posture_invalid")
        if _strings(promotion.get("certified_candidate_ids")):
            issues.append(f"{prefix}_certification_invalid")
    return tuple(sorted(set(issues)))


def _authority_source_admission_predicate_provenance(
    admission_kind: str,
    *,
    predecessor_required: bool,
) -> list[dict[str, object]]:
    """Return the exhaustive admission predicates for one recording union arm."""

    predicates: list[dict[str, object]] = [
        {
            "predicate": "authority_source_admission_kind",
            "provenance": "recomputed",
            "decisive": True,
            "disposition": "accepted",
        },
        {
            "predicate": "governed_role_binding",
            "provenance": "recomputed",
            "decisive": True,
            "disposition": "accepted",
        },
        {
            "predicate": "recording_base_binding",
            "provenance": "recomputed",
            "decisive": True,
            "disposition": "accepted",
        },
        {
            "predicate": "isolated_verification_authority_source",
            "provenance": "recomputed",
            "decisive": True,
            "disposition": "accepted",
        },
    ]
    if admission_kind == "migrated":
        predicates.append(
            {
                "predicate": "migration_receipt_chain_valid",
                "provenance": "recomputed",
                "decisive": True,
                "disposition": "accepted",
            }
        )
    if predecessor_required:
        predicates.append(
            {
                "predicate": "canonical_predecessor_recording_binding",
                "provenance": "recomputed",
                "decisive": True,
                "disposition": "accepted",
            }
        )
    return predicates


def _authority_source_recording_base(
    recording: Mapping[str, Any],
) -> dict[str, Any]:
    """Return the bytes bound before admission and migration envelopes."""

    base = copy.deepcopy(dict(recording))
    base.pop("recording_content_hash", None)
    base.pop("authority_source_admission", None)
    base.pop("authority_source_migration_receipt", None)
    return base


def _build_authority_source_admission(
    recording: Mapping[str, Any],
    *,
    admission_kind: str,
    expected_role: str,
) -> dict[str, Any]:
    """Build one content-bound controlled-at-capture or migrated admission."""

    if recording.get("schema_version") != _DOMAIN_RUN_RECORDING_SCHEMA_VERSION:
        raise UniversalityContractError("authority_source_recording_schema_mismatch")
    if admission_kind not in {"controlled_at_capture", "migrated"}:
        raise UniversalityContractError("authority_source_admission_kind_invalid")
    receipt = _mapping(recording.get("authority_source_migration_receipt"))
    if admission_kind == "controlled_at_capture" and receipt:
        raise UniversalityContractError("authority_source_controlled_capture_receipt_present")
    if admission_kind == "migrated" and not receipt:
        raise UniversalityContractError("authority_source_migration_receipt_missing")
    if recording.get("role") != expected_role:
        raise UniversalityContractError("authority_source_recording_role_mismatch")
    required_predecessor = _AUTHORITY_SOURCE_REQUIRED_PREDECESSOR_RECORDING_HASHES.get(
        expected_role
    )
    if required_predecessor is not None and admission_kind != "migrated":
        raise UniversalityContractError("authority_source_required_migration_missing")
    if (
        required_predecessor is not None
        and receipt.get("historical_recording_content_hash") != required_predecessor
    ):
        raise UniversalityContractError("authority_source_predecessor_recording_mismatch")
    authority_projection = _compiled_authority_source_projection(recording.get("compiled_run"))
    controlled_issues = _controlled_authority_source_projection_issues(authority_projection)
    if controlled_issues:
        raise UniversalityContractError(
            "authority_source_admission_projection_invalid:" + ",".join(controlled_issues)
        )
    payload: dict[str, Any] = {
        "schema_version": _AUTHORITY_SOURCE_ADMISSION_SCHEMA_VERSION,
        "admission_kind": admission_kind,
        "governed_role": expected_role,
        "source_rule": "governed_recomputation_uses_isolated_verification_state",
        "controlled_recording_base_content_hash": _semantic_hash(
            _authority_source_recording_base(recording)
        ),
        "compiled_run_content_hash": recording.get("compiled_run_content_hash"),
        "authority_projection": authority_projection,
        "migration_receipt_content_hash": (
            receipt.get("receipt_content_hash") if receipt else None
        ),
        "required_predecessor_recording_content_hash": required_predecessor,
        "predicate_provenance": (
            _authority_source_admission_predicate_provenance(
                admission_kind,
                predecessor_required=required_predecessor is not None,
            )
        ),
    }
    payload["admission_content_hash"] = _semantic_hash(payload)
    return payload


def _authority_source_admission_issues(
    recording: Mapping[str, Any],
    *,
    replayed_domain_run: Mapping[str, Any],
    expected_role: str,
) -> tuple[str, ...]:
    """Verify the required authority-source admission and its lineage arm."""

    if recording.get("schema_version") != _DOMAIN_RUN_RECORDING_SCHEMA_VERSION:
        return ("authority_source_recording_schema_mismatch",)
    admission = _mapping(recording.get("authority_source_admission"))
    if not admission:
        return ("authority_source_admission_missing",)
    issues: list[str] = []
    stable_admission = {
        key: value for key, value in admission.items() if key != "admission_content_hash"
    }
    if admission.get("admission_content_hash") != _semantic_hash(stable_admission):
        issues.append("authority_source_admission_hash_mismatch")
    if admission.get("schema_version") != _AUTHORITY_SOURCE_ADMISSION_SCHEMA_VERSION:
        issues.append("authority_source_admission_schema_mismatch")
    admission_kind = str(admission.get("admission_kind") or "")
    if recording.get("role") != expected_role:
        issues.append("authority_source_recording_role_mismatch")
    if replayed_domain_run and replayed_domain_run.get("domain_role") != expected_role:
        issues.append("authority_source_domain_role_mismatch")
    required_predecessor = _AUTHORITY_SOURCE_REQUIRED_PREDECESSOR_RECORDING_HASHES.get(
        expected_role
    )
    if admission_kind not in {"controlled_at_capture", "migrated"}:
        issues.append("authority_source_admission_kind_invalid")
    if admission.get("source_rule") != ("governed_recomputation_uses_isolated_verification_state"):
        issues.append("authority_source_admission_rule_mismatch")
    if admission.get("governed_role") != expected_role:
        issues.append("authority_source_admission_role_binding_mismatch")
    if admission.get("predicate_provenance") != (
        _authority_source_admission_predicate_provenance(
            admission_kind,
            predecessor_required=required_predecessor is not None,
        )
    ):
        issues.append("authority_source_admission_predicate_provenance_mismatch")
    if admission.get("required_predecessor_recording_content_hash") != (required_predecessor):
        issues.append("authority_source_predecessor_binding_mismatch")
    if admission.get("controlled_recording_base_content_hash") != _semantic_hash(
        _authority_source_recording_base(recording)
    ):
        issues.append("authority_source_recording_base_binding_mismatch")
    if admission.get("compiled_run_content_hash") != recording.get("compiled_run_content_hash"):
        issues.append("authority_source_admission_compiled_binding_mismatch")
    authority_projection = _compiled_authority_source_projection(recording.get("compiled_run"))
    if admission.get("authority_projection") != authority_projection:
        issues.append("authority_source_admission_projection_mismatch")
    issues.extend(_controlled_authority_source_projection_issues(authority_projection))

    receipt = _mapping(recording.get("authority_source_migration_receipt"))
    if required_predecessor is not None:
        if admission_kind != "migrated":
            issues.append("authority_source_required_migration_missing")
        if receipt.get("historical_recording_content_hash") != required_predecessor:
            issues.append("authority_source_predecessor_recording_mismatch")
    if admission_kind == "controlled_at_capture":
        if receipt:
            issues.append("authority_source_controlled_capture_receipt_present")
        if admission.get("migration_receipt_content_hash") is not None:
            issues.append("authority_source_controlled_capture_receipt_binding_present")
    elif admission_kind == "migrated":
        if not receipt:
            issues.append("authority_source_migration_receipt_missing")
        else:
            if admission.get("migration_receipt_content_hash") != receipt.get(
                "receipt_content_hash"
            ):
                issues.append("authority_source_migration_receipt_binding_mismatch")
            issues.extend(
                _authority_source_migration_receipt_issues(
                    recording,
                    replayed_domain_run=replayed_domain_run,
                )
            )
    return tuple(sorted(set(issues)))


def _authority_source_stable_projection(
    value: object,
    *,
    path: str = "",
) -> object:
    """Normalize only content identities and declared authority-source fields."""

    if isinstance(value, Mapping):
        normalized: dict[str, object] = {}
        for key, child in value.items():
            child_path = f"{path}.{key}" if path else str(key)
            if child_path in _AUTHORITY_SOURCE_MIGRATION_FIELDS:
                continue
            normalized[str(key)] = _authority_source_stable_projection(
                child,
                path=child_path,
            )
        if path == "stage_trace.promotion":
            normalized["authority_source_migration"] = "<controlled>"
        return normalized
    if isinstance(value, list):
        return [
            _authority_source_stable_projection(
                child,
                path=f"{path}[{index}]",
            )
            for index, child in enumerate(value)
        ]
    if _CONTEXT_REBIND_IDENTITY_FIELD_PATTERN.search(path) is not None:
        return "<content-identity>"
    return copy.deepcopy(value)


def _authority_source_migration_semantic_diff_paths(
    historical: Mapping[str, Any],
    replayed: Mapping[str, Any],
) -> tuple[str, ...]:
    """Return changes outside identities and the declared authority seam."""

    return tuple(
        path
        for path in _projection_diff_paths(historical, replayed)
        if _CONTEXT_REBIND_IDENTITY_FIELD_PATTERN.search(path) is None
        and path not in _AUTHORITY_SOURCE_MIGRATION_FIELDS
    )


def _build_authority_source_migration_receipt(
    *,
    historical_recording: Mapping[str, Any],
    refreshed_recording: Mapping[str, Any],
    historical_domain_run: Mapping[str, Any],
    replayed_domain_run: Mapping[str, Any],
) -> dict[str, Any]:
    """Bind the one-time move from ambient authority state to verification."""

    historical_stable = {
        key: value for key, value in historical_recording.items() if key != "recording_content_hash"
    }
    if historical_recording.get("recording_content_hash") != _semantic_hash(historical_stable):
        raise UniversalityContractError("authority_source_historical_recording_hash_mismatch")
    refreshed_stable = {
        key: value for key, value in refreshed_recording.items() if key != "recording_content_hash"
    }
    if refreshed_recording.get("recording_content_hash") != _semantic_hash(refreshed_stable):
        raise UniversalityContractError("authority_source_replayed_recording_hash_mismatch")
    if historical_domain_run.get("recording_content_hash") != (
        historical_recording.get("recording_content_hash")
    ):
        raise UniversalityContractError("authority_source_historical_route_recording_mismatch")
    prior_context_receipt = _mapping(historical_recording.get("historical_context_rebind_receipt"))
    if prior_context_receipt:
        prior_issues = _historical_context_rebind_receipt_issues(
            historical_recording,
            replayed_domain_run=historical_domain_run,
        )
        if prior_issues:
            raise UniversalityContractError(
                "authority_source_prior_context_receipt_invalid:" + ",".join(prior_issues)
            )
    prior_authority_receipt = _mapping(
        historical_recording.get("authority_source_migration_receipt")
    )
    if prior_authority_receipt:
        prior_issues = _authority_source_migration_receipt_issues(
            historical_recording,
            replayed_domain_run=historical_domain_run,
        )
        if prior_issues:
            raise UniversalityContractError(
                "authority_source_prior_migration_receipt_invalid:" + ",".join(prior_issues)
            )
    if _mapping(historical_recording.get("compiler_recording")) != _mapping(
        refreshed_recording.get("compiler_recording")
    ):
        raise UniversalityContractError("authority_source_compiler_evidence_drift")
    if _mapping(historical_recording.get("n4_recording")) != _mapping(
        refreshed_recording.get("n4_recording")
    ):
        raise UniversalityContractError("authority_source_n4_evidence_drift")
    if historical_recording.get("cycle_substrate_context_content_hash") != refreshed_recording.get(
        "cycle_substrate_context_content_hash"
    ):
        raise UniversalityContractError("authority_source_context_binding_drift")
    historical_projection = _compiled_authority_source_projection(
        historical_recording.get("compiled_run")
    )
    replayed_projection = _compiled_authority_source_projection(
        refreshed_recording.get("compiled_run")
    )
    controlled_issues = _controlled_authority_source_projection_issues(replayed_projection)
    if controlled_issues:
        raise UniversalityContractError(
            "authority_source_replayed_projection_invalid:" + ",".join(controlled_issues)
        )
    if not _controlled_authority_source_projection_issues(historical_projection):
        raise UniversalityContractError("authority_source_historical_projection_already_controlled")
    if historical_recording.get("compiled_run_content_hash") == (
        refreshed_recording.get("compiled_run_content_hash")
    ):
        raise UniversalityContractError("authority_source_compiled_run_unchanged")
    changed_paths = _projection_diff_paths(
        historical_domain_run,
        replayed_domain_run,
    )
    semantic_paths = _authority_source_migration_semantic_diff_paths(
        historical_domain_run,
        replayed_domain_run,
    )
    declared_paths = {path for path in changed_paths if path in _AUTHORITY_SOURCE_MIGRATION_FIELDS}
    if semantic_paths or declared_paths != _AUTHORITY_SOURCE_MIGRATION_FIELDS:
        details = sorted(
            set(semantic_paths) | (_AUTHORITY_SOURCE_MIGRATION_FIELDS - declared_paths)
        )
        raise UniversalityContractError(
            "authority_source_migration_semantic_drift:" + ",".join(details)
        )
    payload: dict[str, Any] = {
        "schema_version": _AUTHORITY_SOURCE_MIGRATION_SCHEMA_VERSION,
        "eligible_issue_set": ["ambient_authority_state_not_declared"],
        "migration_reason": _AUTHORITY_SOURCE_MIGRATION_REASON,
        "defect_id": "GY-DEF6",
        "source_rule": "governed_recomputation_uses_isolated_verification_state",
        "consumer_effect": "non_authorizing_verification_only",
        "predicate_provenance": _authority_source_predicate_provenance(),
        "historical_recording": copy.deepcopy(dict(historical_recording)),
        "historical_recording_content_hash": historical_recording.get("recording_content_hash"),
        "replayed_recording_content_hash_before_receipt": (
            refreshed_recording.get("recording_content_hash")
        ),
        "historical_compiled_run_content_hash": historical_recording.get(
            "compiled_run_content_hash"
        ),
        "replayed_compiled_run_content_hash": refreshed_recording.get("compiled_run_content_hash"),
        "compiler_recording_content_hash": _mapping(
            refreshed_recording.get("compiler_recording")
        ).get("recording_content_hash"),
        "n4_recording_content_hash": _mapping(refreshed_recording.get("n4_recording")).get(
            "recording_content_hash"
        ),
        "cycle_substrate_context_content_hash": refreshed_recording.get(
            "cycle_substrate_context_content_hash"
        ),
        "historical_authority_projection": historical_projection,
        "replayed_authority_projection": replayed_projection,
        "changed_paths": list(changed_paths),
        "historical_route_projection": copy.deepcopy(dict(historical_domain_run)),
        "historical_route_projection_content_hash": _semantic_hash(
            _authority_source_stable_projection(historical_domain_run)
        ),
        "replayed_route_projection_content_hash": _semantic_hash(
            _authority_source_stable_projection(replayed_domain_run)
        ),
        "prior_context_rebind_receipt": copy.deepcopy(prior_context_receipt),
        "prior_context_rebind_receipt_content_hash": (
            prior_context_receipt.get("receipt_content_hash") if prior_context_receipt else None
        ),
        "prior_authority_source_migration_receipt": copy.deepcopy(prior_authority_receipt),
        "prior_authority_source_migration_receipt_content_hash": (
            prior_authority_receipt.get("receipt_content_hash") if prior_authority_receipt else None
        ),
    }
    payload["receipt_content_hash"] = _semantic_hash(payload)
    return payload


def _attach_authority_source_migration_receipt(
    *,
    historical_recording: Mapping[str, Any],
    refreshed_recording: Mapping[str, Any],
    historical_domain_run: Mapping[str, Any],
    replayed_domain_run: Mapping[str, Any],
    expected_role: str,
) -> dict[str, Any]:
    """Attach and content-bind one authority-source migration link."""

    receipt = _build_authority_source_migration_receipt(
        historical_recording=historical_recording,
        refreshed_recording=refreshed_recording,
        historical_domain_run=historical_domain_run,
        replayed_domain_run=replayed_domain_run,
    )
    normalized = copy.deepcopy(dict(refreshed_recording))
    normalized["authority_source_migration_receipt"] = receipt
    normalized["authority_source_admission"] = _build_authority_source_admission(
        normalized,
        admission_kind="migrated",
        expected_role=expected_role,
    )
    normalized["recording_content_hash"] = _semantic_hash(
        {key: value for key, value in normalized.items() if key != "recording_content_hash"}
    )
    return normalized


def _reissue_authority_source_envelopes_after_comparison_migration(
    recording: Mapping[str, Any],
    *,
    prior_admission: Mapping[str, Any],
    prior_migration_receipt: Mapping[str, Any],
    replayed_domain_run: Mapping[str, Any],
    expected_role: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Rebind derived authority envelopes after a semantic-lineage addition.

    Historical evidence and every pre-existing raw promotion row are retained.
    Only the current recording/compiled/route identities and their enclosing
    admission hashes are reissued.
    """

    if recording.get("historical_context_rebind_receipt"):
        raise UniversalityContractError("comparison_migration_context_rebind_requires_owner")
    normalized = copy.deepcopy(dict(recording))
    route = copy.deepcopy(dict(replayed_domain_run))
    admission_kind = str(prior_admission.get("admission_kind") or "")
    if admission_kind == "migrated":
        if not prior_migration_receipt:
            raise UniversalityContractError("comparison_migration_prior_authority_receipt_missing")
        receipt = copy.deepcopy(dict(prior_migration_receipt))
        current_base = _authority_source_recording_base(normalized)
        current_base.pop("historical_context_rebind_receipt", None)
        current_base["recording_content_hash"] = _semantic_hash(current_base)
        receipt["replayed_recording_content_hash_before_receipt"] = current_base[
            "recording_content_hash"
        ]
        receipt["replayed_compiled_run_content_hash"] = normalized.get("compiled_run_content_hash")
        receipt["replayed_authority_projection"] = _compiled_authority_source_projection(
            normalized.get("compiled_run")
        )
        historical_route = _mapping(receipt.get("historical_route_projection"))
        receipt["changed_paths"] = list(_projection_diff_paths(historical_route, route))
        receipt["replayed_route_projection_content_hash"] = _semantic_hash(
            _authority_source_stable_projection(route)
        )
        receipt["receipt_content_hash"] = _semantic_hash(
            {key: item for key, item in receipt.items() if key != "receipt_content_hash"}
        )
        normalized["authority_source_migration_receipt"] = receipt
    elif admission_kind != "controlled_at_capture":
        raise UniversalityContractError("comparison_migration_prior_admission_kind_invalid")
    normalized["authority_source_admission"] = _build_authority_source_admission(
        normalized,
        admission_kind=admission_kind,
        expected_role=expected_role,
    )
    normalized["recording_content_hash"] = _semantic_hash(
        {key: item for key, item in normalized.items() if key != "recording_content_hash"}
    )
    route["recording_content_hash"] = normalized["recording_content_hash"]
    route["content_hash"] = _semantic_hash(
        {key: item for key, item in route.items() if key != "content_hash"}
    )
    if admission_kind == "migrated":
        receipt = _mapping(normalized.get("authority_source_migration_receipt"))
        historical_route = _mapping(receipt.get("historical_route_projection"))
        receipt["changed_paths"] = list(_projection_diff_paths(historical_route, route))
        receipt["replayed_route_projection_content_hash"] = _semantic_hash(
            _authority_source_stable_projection(route)
        )
        receipt["receipt_content_hash"] = _semantic_hash(
            {key: item for key, item in receipt.items() if key != "receipt_content_hash"}
        )
        normalized["authority_source_migration_receipt"] = receipt
        normalized["authority_source_admission"] = _build_authority_source_admission(
            normalized,
            admission_kind=admission_kind,
            expected_role=expected_role,
        )
        normalized["recording_content_hash"] = _semantic_hash(
            {key: item for key, item in normalized.items() if key != "recording_content_hash"}
        )
        route["recording_content_hash"] = normalized["recording_content_hash"]
        route["content_hash"] = _semantic_hash(
            {key: item for key, item in route.items() if key != "content_hash"}
        )
    return normalized, route


def _authority_source_migration_receipt_issues(
    recording: Mapping[str, Any],
    *,
    replayed_domain_run: Mapping[str, Any],
) -> tuple[str, ...]:
    """Recompute one authority-source migration and its predecessor chain."""

    receipt = _mapping(recording.get("authority_source_migration_receipt"))
    if not receipt:
        return ("authority_source_migration_receipt_missing",)
    issues: list[str] = []
    stable_receipt = {key: value for key, value in receipt.items() if key != "receipt_content_hash"}
    if receipt.get("receipt_content_hash") != _semantic_hash(stable_receipt):
        issues.append("authority_source_migration_receipt_hash_mismatch")
    if receipt.get("schema_version") != _AUTHORITY_SOURCE_MIGRATION_SCHEMA_VERSION:
        issues.append("authority_source_migration_receipt_schema_mismatch")
    if receipt.get("eligible_issue_set") != ["ambient_authority_state_not_declared"]:
        issues.append("authority_source_migration_issue_set_mismatch")
    if receipt.get("migration_reason") != _AUTHORITY_SOURCE_MIGRATION_REASON:
        issues.append("authority_source_migration_reason_mismatch")
    if receipt.get("defect_id") != "GY-DEF6":
        issues.append("authority_source_migration_defect_mismatch")
    if receipt.get("source_rule") != ("governed_recomputation_uses_isolated_verification_state"):
        issues.append("authority_source_migration_rule_mismatch")
    if receipt.get("consumer_effect") != "non_authorizing_verification_only":
        issues.append("authority_source_migration_consumer_effect_mismatch")
    if receipt.get("predicate_provenance") != (_authority_source_predicate_provenance()):
        issues.append("authority_source_migration_predicate_provenance_mismatch")

    historical_recording = _mapping(receipt.get("historical_recording"))
    historical_stable = {
        key: value for key, value in historical_recording.items() if key != "recording_content_hash"
    }
    if historical_recording.get("recording_content_hash") != _semantic_hash(historical_stable):
        issues.append("authority_source_historical_recording_hash_mismatch")
    if receipt.get("historical_recording_content_hash") != (
        historical_recording.get("recording_content_hash")
    ):
        issues.append("authority_source_historical_recording_binding_mismatch")
    historical_route = _mapping(receipt.get("historical_route_projection"))
    if historical_route.get("recording_content_hash") != (
        historical_recording.get("recording_content_hash")
    ):
        issues.append("authority_source_historical_route_recording_mismatch")

    prior_context = _mapping(historical_recording.get("historical_context_rebind_receipt"))
    if receipt.get("prior_context_rebind_receipt") != prior_context:
        issues.append("authority_source_prior_context_receipt_binding_mismatch")
    if receipt.get("prior_context_rebind_receipt_content_hash") != (
        prior_context.get("receipt_content_hash") if prior_context else None
    ):
        issues.append("authority_source_prior_context_receipt_hash_mismatch")
    if prior_context:
        issues.extend(
            "authority_source_prior_context:" + issue
            for issue in _historical_context_rebind_receipt_issues(
                historical_recording,
                replayed_domain_run=historical_route,
            )
        )
    prior_authority = _mapping(historical_recording.get("authority_source_migration_receipt"))
    if receipt.get("prior_authority_source_migration_receipt") != prior_authority:
        issues.append("authority_source_prior_migration_receipt_binding_mismatch")
    if receipt.get("prior_authority_source_migration_receipt_content_hash") != (
        prior_authority.get("receipt_content_hash") if prior_authority else None
    ):
        issues.append("authority_source_prior_migration_receipt_hash_mismatch")
    if prior_authority:
        issues.extend(
            "authority_source_prior_migration:" + issue
            for issue in _authority_source_migration_receipt_issues(
                historical_recording,
                replayed_domain_run=historical_route,
            )
        )

    current_base = _authority_source_recording_base(recording)
    current_base.pop("historical_context_rebind_receipt", None)
    current_base["recording_content_hash"] = _semantic_hash(current_base)
    if receipt.get("replayed_recording_content_hash_before_receipt") != (
        current_base.get("recording_content_hash")
    ):
        issues.append("authority_source_replayed_recording_binding_mismatch")
    if _mapping(historical_recording.get("compiler_recording")) != _mapping(
        current_base.get("compiler_recording")
    ):
        issues.append("authority_source_compiler_evidence_drift")
    if _mapping(historical_recording.get("n4_recording")) != _mapping(
        current_base.get("n4_recording")
    ):
        issues.append("authority_source_n4_evidence_drift")
    if historical_recording.get("cycle_substrate_context_content_hash") != current_base.get(
        "cycle_substrate_context_content_hash"
    ):
        issues.append("authority_source_context_binding_drift")
    if receipt.get("compiler_recording_content_hash") != _mapping(
        current_base.get("compiler_recording")
    ).get("recording_content_hash"):
        issues.append("authority_source_compiler_hash_binding_mismatch")
    if receipt.get("n4_recording_content_hash") != _mapping(current_base.get("n4_recording")).get(
        "recording_content_hash"
    ):
        issues.append("authority_source_n4_hash_binding_mismatch")
    if receipt.get("cycle_substrate_context_content_hash") != current_base.get(
        "cycle_substrate_context_content_hash"
    ):
        issues.append("authority_source_context_hash_binding_mismatch")
    if receipt.get("historical_compiled_run_content_hash") != (
        historical_recording.get("compiled_run_content_hash")
    ):
        issues.append("authority_source_historical_compiled_binding_mismatch")
    if receipt.get("replayed_compiled_run_content_hash") != current_base.get(
        "compiled_run_content_hash"
    ):
        issues.append("authority_source_replayed_compiled_binding_mismatch")
    historical_authority = _compiled_authority_source_projection(
        historical_recording.get("compiled_run")
    )
    replayed_authority = _compiled_authority_source_projection(current_base.get("compiled_run"))
    if receipt.get("historical_authority_projection") != historical_authority:
        issues.append("authority_source_historical_projection_mismatch")
    if receipt.get("replayed_authority_projection") != replayed_authority:
        issues.append("authority_source_replayed_projection_mismatch")
    issues.extend(_controlled_authority_source_projection_issues(replayed_authority))

    changed_paths = _projection_diff_paths(
        historical_route,
        replayed_domain_run,
    )
    if receipt.get("changed_paths") != list(changed_paths):
        issues.append("authority_source_migration_changed_paths_mismatch")
    if _authority_source_migration_semantic_diff_paths(
        historical_route,
        replayed_domain_run,
    ):
        issues.append("authority_source_migration_semantic_drift")
    if {
        path for path in changed_paths if path in _AUTHORITY_SOURCE_MIGRATION_FIELDS
    } != _AUTHORITY_SOURCE_MIGRATION_FIELDS:
        issues.append("authority_source_migration_declared_paths_mismatch")
    if receipt.get("historical_route_projection_content_hash") != _semantic_hash(
        _authority_source_stable_projection(historical_route)
    ):
        issues.append("authority_source_historical_route_hash_mismatch")
    if receipt.get("replayed_route_projection_content_hash") != _semantic_hash(
        _authority_source_stable_projection(replayed_domain_run)
    ):
        issues.append("authority_source_replayed_route_hash_mismatch")
    if replayed_domain_run.get("recording_content_hash") != recording.get("recording_content_hash"):
        issues.append("authority_source_current_route_recording_mismatch")
    return tuple(sorted(set(issues)))


def _n4_response_bindings(
    recording: Mapping[str, Any],
) -> tuple[list[str], list[str]]:
    """Verify and return prompt/raw hashes for one frozen N4 call set."""

    prompts: list[str] = []
    raw_hashes: list[str] = []
    responses = _mappings(recording.get("responses"))
    if not responses:
        raise UniversalityContractError("proof_n4_recording_responses_missing")
    for response in responses:
        raw = response.get("raw_response")
        raw_hash = str(response.get("raw_response_hash") or "")
        if (
            not isinstance(raw, str)
            or response.get("raw_llm_response") != raw
            or raw_hash != _semantic_hash(raw)
        ):
            raise UniversalityContractError("proof_n4_recording_raw_response_hash_mismatch")
        prompts.append(str(response.get("prompt_hash") or ""))
        raw_hashes.append(raw_hash)
    return prompts, raw_hashes


def _build_historical_n4_projection_rebind_receipt(
    recording: Mapping[str, Any],
    *,
    replayed_projection: Mapping[str, Any],
    context_rebind: tuple[str, str] | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Bind one exact provenance-only N4 projection rebase."""

    historical_projection = _mapping(recording.get("owner_result_projection"))
    changed_paths = _projection_diff_paths(
        historical_projection,
        replayed_projection,
    )
    atom_readdress_paths = tuple(
        path
        for path in changed_paths
        if _HISTORICAL_N4_ATOM_READDRESS_FIELD_PATTERN.fullmatch(path) is not None
    )
    semantic_readdress = bool(atom_readdress_paths)
    atom_readdress_witnesses: list[dict[str, Any]] = []
    reissue_registry: dict[str, Any] = {}
    if semantic_readdress:
        if context_rebind is None or repo_root is None:
            raise UniversalityContractError("proof_n4_atom_readdress_owner_context_missing")
        reissue_registry = _load_wmr_reissue_registry(repo_root)
        atom_readdress_witnesses = _build_n4_atom_readdress_witnesses(
            historical_projection,
            replayed_projection,
            current_atoms=_current_cg0_atom_map(repo_root),
            reissue_registry=reissue_registry,
        )
    disallowed_paths = tuple(
        path
        for path in changed_paths
        if not _n4_projection_rebind_path_allowed(
            path,
            context_rebind=context_rebind is not None,
            semantic_readdress=semantic_readdress,
        )
    )
    if not changed_paths or disallowed_paths:
        suffix = ":" + ",".join(disallowed_paths) if disallowed_paths else ""
        raise UniversalityContractError("proof_n4_owner_projection_replay_drift" + suffix)
    prompts, raw_hashes = _n4_response_bindings(recording)
    historical_prompts = _strings(historical_projection.get("exact_call_prompt_hashes"))
    replayed_prompts = _strings(replayed_projection.get("exact_call_prompt_hashes"))
    prior_receipt = _mapping(recording.get("historical_projection_rebind_receipt"))
    prior_is_context_rebind = prior_receipt.get("schema_version") in {
        _HISTORICAL_N4_CONTEXT_REBIND_SCHEMA_VERSION,
        _HISTORICAL_N4_SEMANTIC_READDRESS_SCHEMA_VERSION,
    }
    expected_historical_prompts = (
        _strings(prior_receipt.get("replayed_prompt_hashes"))
        if context_rebind is not None and prior_is_context_rebind
        else prompts
    )
    if historical_prompts != expected_historical_prompts:
        raise UniversalityContractError("proof_n4_projection_prompt_binding_drift")
    if context_rebind is None and replayed_prompts != prompts:
        raise UniversalityContractError("proof_n4_projection_prompt_binding_drift")
    if context_rebind is not None and (
        len(replayed_prompts) != len(prompts)
        or any(not item.startswith("sha256:") for item in replayed_prompts)
    ):
        raise UniversalityContractError("proof_n4_projection_prompt_binding_drift")
    for projection in (historical_projection, replayed_projection):
        if _strings(projection.get("raw_response_hashes")) != raw_hashes:
            raise UniversalityContractError("proof_n4_projection_response_binding_drift")
    if context_rebind is None:
        payload: dict[str, Any] = {
            "schema_version": _HISTORICAL_N4_PROJECTION_REBIND_SCHEMA_VERSION,
            "eligible_issue_set": ["proof_n4_owner_projection_replay_drift"],
            "changed_paths": list(changed_paths),
            "historical_owner_result_projection": copy.deepcopy(historical_projection),
            "historical_projection_content_hash": _semantic_hash(historical_projection),
            "replayed_projection_content_hash": _semantic_hash(replayed_projection),
            "prompt_hashes": prompts,
            "raw_response_hashes": raw_hashes,
        }
    else:
        if not prior_receipt or _historical_n4_projection_rebind_receipt_issues(
            recording,
            repo_root=repo_root,
        ):
            raise UniversalityContractError("proof_n4_projection_rebind_receipt_invalid")
        historical_context_hash, replayed_context_hash = context_rebind
        if (
            not historical_context_hash
            or not replayed_context_hash
            or historical_context_hash == replayed_context_hash
        ):
            raise UniversalityContractError("proof_n4_projection_context_binding_drift")
        payload = {
            "schema_version": (
                _HISTORICAL_N4_SEMANTIC_READDRESS_SCHEMA_VERSION
                if semantic_readdress
                else _HISTORICAL_N4_CONTEXT_REBIND_SCHEMA_VERSION
            ),
            "eligible_issue_set": [
                "domain_run_context_binding_drift",
                "proof_n4_owner_projection_replay_drift",
            ],
            "changed_paths": list(changed_paths),
            "historical_owner_result_projection": copy.deepcopy(historical_projection),
            "historical_projection_content_hash": _semantic_hash(historical_projection),
            "replayed_projection_content_hash": _semantic_hash(replayed_projection),
            "historical_prompt_hashes": historical_prompts,
            "replayed_prompt_hashes": replayed_prompts,
            "raw_response_hashes": raw_hashes,
            "historical_context_content_hash": historical_context_hash,
            "replayed_context_content_hash": replayed_context_hash,
            "prior_receipt": copy.deepcopy(prior_receipt),
        }
        if semantic_readdress:
            payload["atom_readdress_witnesses"] = atom_readdress_witnesses
            payload["wmr_reissue_registry"] = copy.deepcopy(reissue_registry)
            payload["wmr_reissue_registry_content_hash"] = _semantic_hash(reissue_registry)
    payload["receipt_content_hash"] = _semantic_hash(payload)
    return payload


def _historical_n4_projection_rebind_receipt_issues(
    recording: Mapping[str, Any],
    *,
    repo_root: Path | None = None,
) -> tuple[str, ...]:
    """Recompute the narrow historical projection-rebind receipt."""

    receipt = _mapping(recording.get("historical_projection_rebind_receipt"))
    if not receipt:
        return ("proof_n4_projection_rebind_receipt_missing",)
    issues: list[str] = []
    stable_receipt = {key: value for key, value in receipt.items() if key != "receipt_content_hash"}
    if receipt.get("receipt_content_hash") != _semantic_hash(stable_receipt):
        issues.append("proof_n4_projection_rebind_receipt_hash_mismatch")
    schema_version = receipt.get("schema_version")
    semantic_readdress = schema_version == _HISTORICAL_N4_SEMANTIC_READDRESS_SCHEMA_VERSION
    context_rebind = schema_version in {
        _HISTORICAL_N4_CONTEXT_REBIND_SCHEMA_VERSION,
        _HISTORICAL_N4_SEMANTIC_READDRESS_SCHEMA_VERSION,
    }
    if schema_version not in {
        _HISTORICAL_N4_PROJECTION_REBIND_SCHEMA_VERSION,
        _HISTORICAL_N4_CONTEXT_REBIND_SCHEMA_VERSION,
        _HISTORICAL_N4_SEMANTIC_READDRESS_SCHEMA_VERSION,
    }:
        issues.append("proof_n4_projection_rebind_receipt_schema_mismatch")
    expected_issue_set = (
        [
            "domain_run_context_binding_drift",
            "proof_n4_owner_projection_replay_drift",
        ]
        if context_rebind
        else ["proof_n4_owner_projection_replay_drift"]
    )
    if receipt.get("eligible_issue_set") != expected_issue_set:
        issues.append("proof_n4_projection_rebind_issue_set_mismatch")

    historical_projection = _mapping(receipt.get("historical_owner_result_projection"))
    replayed_projection = _mapping(recording.get("owner_result_projection"))
    changed_paths = _projection_diff_paths(
        historical_projection,
        replayed_projection,
    )
    if list(changed_paths) != receipt.get("changed_paths") or not changed_paths:
        issues.append("proof_n4_projection_rebind_changed_paths_mismatch")
    if any(
        not _n4_projection_rebind_path_allowed(
            path,
            context_rebind=context_rebind,
            semantic_readdress=semantic_readdress,
        )
        for path in changed_paths
    ):
        issues.append("proof_n4_projection_rebind_non_identity_drift")
    if receipt.get("historical_projection_content_hash") != _semantic_hash(historical_projection):
        issues.append("proof_n4_historical_projection_hash_mismatch")
    if receipt.get("replayed_projection_content_hash") != _semantic_hash(replayed_projection):
        issues.append("proof_n4_replayed_projection_hash_mismatch")
    if semantic_readdress:
        recorded_registry = _mapping(receipt.get("wmr_reissue_registry"))
        if receipt.get("wmr_reissue_registry_content_hash") != _semantic_hash(recorded_registry):
            issues.append("proof_n4_atom_readdress_registry_hash_mismatch")
        if repo_root is None:
            issues.append("proof_n4_atom_readdress_owner_context_missing")
        else:
            try:
                current_registry = _load_wmr_reissue_registry(repo_root)
                current_atoms = _current_cg0_atom_map(repo_root)
            except UniversalityContractError as exc:
                issues.append(str(exc).partition(":")[0])
            else:
                if recorded_registry != current_registry:
                    issues.append("proof_n4_atom_readdress_registry_drift")
                issues.extend(
                    _n4_atom_readdress_witness_issues(
                        historical_projection,
                        replayed_projection,
                        witnesses=_mappings(receipt.get("atom_readdress_witnesses")),
                        current_atoms=current_atoms,
                        reissue_registry=current_registry,
                    )
                )
    try:
        prompts, raw_hashes = _n4_response_bindings(recording)
    except UniversalityContractError as exc:
        issues.append(str(exc))
    else:
        if receipt.get("raw_response_hashes") != raw_hashes:
            issues.append("proof_n4_projection_rebind_raw_hash_mismatch")
        if _strings(replayed_projection.get("raw_response_hashes")) != raw_hashes:
            issues.append("proof_n4_replayed_projection_response_drift")
        if context_rebind:
            historical_prompts = _strings(historical_projection.get("exact_call_prompt_hashes"))
            replayed_prompts = _strings(replayed_projection.get("exact_call_prompt_hashes"))
            prior_receipt = _mapping(receipt.get("prior_receipt"))
            prior_is_context_rebind = prior_receipt.get("schema_version") in {
                _HISTORICAL_N4_CONTEXT_REBIND_SCHEMA_VERSION,
                _HISTORICAL_N4_SEMANTIC_READDRESS_SCHEMA_VERSION,
            }
            expected_historical_prompts = (
                _strings(prior_receipt.get("replayed_prompt_hashes"))
                if prior_is_context_rebind
                else prompts
            )
            if (
                receipt.get("historical_prompt_hashes") != expected_historical_prompts
                or historical_prompts != expected_historical_prompts
            ):
                issues.append("proof_n4_historical_projection_prompt_drift")
            if (
                receipt.get("replayed_prompt_hashes") != replayed_prompts
                or len(replayed_prompts) != len(prompts)
                or any(not item.startswith("sha256:") for item in replayed_prompts)
            ):
                issues.append("proof_n4_replayed_projection_prompt_drift")
            if (
                not receipt.get("historical_context_content_hash")
                or not receipt.get("replayed_context_content_hash")
                or receipt.get("historical_context_content_hash")
                == receipt.get("replayed_context_content_hash")
            ):
                issues.append("proof_n4_projection_context_binding_drift")
            if receipt.get("replayed_context_content_hash") != recording.get(
                "cycle_substrate_context_content_hash"
            ):
                issues.append("proof_n4_projection_current_context_drift")
            if not prior_receipt:
                issues.append("proof_n4_projection_prior_receipt_missing")
            else:
                prior_recording = copy.deepcopy(dict(recording))
                prior_recording["owner_result_projection"] = copy.deepcopy(historical_projection)
                prior_recording["historical_projection_rebind_receipt"] = prior_receipt
                prior_recording["cycle_substrate_context_content_hash"] = receipt.get(
                    "historical_context_content_hash"
                )
                prior_issues = _historical_n4_projection_rebind_receipt_issues(
                    prior_recording,
                    repo_root=repo_root,
                )
                if prior_issues:
                    issues.append("proof_n4_projection_prior_receipt_invalid")
        else:
            if receipt.get("prompt_hashes") != prompts:
                issues.append("proof_n4_projection_rebind_prompt_hash_mismatch")
            if _strings(replayed_projection.get("exact_call_prompt_hashes")) != prompts:
                issues.append("proof_n4_replayed_projection_prompt_drift")
    return tuple(sorted(set(issues)))


def _recompute_historical_n4_recording_content_hash(
    recording: Mapping[str, Any],
) -> str | None:
    """Reconstruct the N4 recording immediately before a context rebind."""

    receipt = _mapping(recording.get("historical_projection_rebind_receipt"))
    if receipt.get("schema_version") not in {
        _HISTORICAL_N4_CONTEXT_REBIND_SCHEMA_VERSION,
        _HISTORICAL_N4_SEMANTIC_READDRESS_SCHEMA_VERSION,
    }:
        return None
    prior_receipt = _mapping(receipt.get("prior_receipt"))
    historical_projection = _mapping(receipt.get("historical_owner_result_projection"))
    historical_context_hash = receipt.get("historical_context_content_hash")
    if not prior_receipt or not historical_projection or not historical_context_hash:
        return None
    historical = copy.deepcopy(dict(recording))
    historical["owner_result_projection"] = copy.deepcopy(historical_projection)
    historical["historical_projection_rebind_receipt"] = copy.deepcopy(prior_receipt)
    historical["cycle_substrate_context_content_hash"] = historical_context_hash
    return _semantic_hash(
        {key: value for key, value in historical.items() if key != "recording_content_hash"}
    )


def _normalize_replayed_n4_recording(
    recording: Mapping[str, Any],
    *,
    replayed_projection: Mapping[str, Any],
    context_rebind: tuple[str, str] | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Rebase one eligible historical projection through a verified receipt."""

    normalized = copy.deepcopy(dict(recording))
    historical_projection = _mapping(recording.get("owner_result_projection"))
    if historical_projection == replayed_projection:
        return normalized
    if _mapping(recording.get("historical_projection_rebind_receipt")) and context_rebind is None:
        raise UniversalityContractError("proof_n4_owner_projection_replay_drift")
    receipt = _build_historical_n4_projection_rebind_receipt(
        recording,
        replayed_projection=replayed_projection,
        context_rebind=context_rebind,
        repo_root=repo_root,
    )
    normalized["owner_result_projection"] = copy.deepcopy(dict(replayed_projection))
    normalized["historical_projection_rebind_receipt"] = receipt
    if context_rebind is not None:
        normalized["cycle_substrate_context_content_hash"] = context_rebind[1]
    normalized["recording_content_hash"] = _semantic_hash(
        {key: value for key, value in normalized.items() if key != "recording_content_hash"}
    )
    return normalized


async def _replay_n4_recording(
    repo_root: Path,
    *,
    problem: object,
    cycle_substrate_context: object | None,
    recording: Mapping[str, Any],
    context_rebind: tuple[str, str] | None = None,
) -> object:
    """Replay real raw generation responses through the current N4 owner."""

    from polisyos.runtime.quality.design_generation import (
        generate_design_candidate_bundle_under_a,
    )
    from tools.quality.validation.check_layer3_gy_design_generation_contract import (
        RecordedGenerationReplayClient,
    )

    stable_recording = {
        key: value for key, value in recording.items() if key != "recording_content_hash"
    }
    if recording.get("recording_content_hash") != _semantic_hash(stable_recording):
        raise UniversalityContractError("proof_n4_recording_content_hash_mismatch")
    historical_receipt = _mapping(recording.get("historical_projection_rebind_receipt"))
    if historical_receipt:
        receipt_issues = _historical_n4_projection_rebind_receipt_issues(
            recording,
            repo_root=repo_root,
        )
        if receipt_issues:
            raise UniversalityContractError(
                "proof_n4_projection_rebind_receipt_invalid:" + ",".join(receipt_issues)
            )
    with _temporary_environment(_mapping(recording.get("effective_environment"))):
        organ_run = await generate_design_candidate_bundle_under_a(
            problem,
            model_id=str(recording.get("model_id") or ""),
            llm_client=RecordedGenerationReplayClient(dict(recording)),
            repo_root=repo_root,
            min_diverse_candidates=3,
            cycle_substrate_context=cycle_substrate_context,
        )
    projection = _n4_owner_projection(organ_run)
    if projection != _mapping(recording.get("owner_result_projection")):
        if historical_receipt:
            if context_rebind is not None:
                _build_historical_n4_projection_rebind_receipt(
                    recording,
                    replayed_projection=projection,
                    context_rebind=context_rebind,
                    repo_root=repo_root,
                )
                return organ_run
            changed_paths = _projection_diff_paths(
                _mapping(recording.get("owner_result_projection")),
                projection,
            )
            raise UniversalityContractError(
                "proof_n4_owner_projection_replay_drift:" + ",".join(changed_paths)
            )
        _build_historical_n4_projection_rebind_receipt(
            recording,
            replayed_projection=projection,
        )
    return organ_run


def _n4_owner_projection(organ_run: object) -> dict[str, Any]:
    """Reuse the established N10a projection over the canonical N4 organ."""

    from tools.quality.validation import check_layer3_gy_second_domain_pack as n10a

    return n10a._n4_owner_result_projection(organ_run)


def _no_context_generation_recording(problem: object) -> dict[str, Any]:
    """Record the typed U4 refusal without retaining fixed-vertical model output."""

    from polisyos.pdc import gy_content_hash

    payload: dict[str, Any] = {
        "schema_version": _NO_CONTEXT_N4_RECORDING_SCHEMA_VERSION,
        "recording_source": "cycle_substrate_context_unavailable",
        "owner": "polisyos.runtime.quality.generation_cycle.N4GenerationPort",
        "status": "cycle_substrate_context_unavailable",
        "design_problem_ref": gy_content_hash(problem.model_dump(mode="json")),
        "cycle_substrate_context_content_hash": None,
    }
    payload["recording_content_hash"] = _semantic_hash(payload)
    return payload


def _verify_superseded_no_context_n4_recording(
    recording: Mapping[str, Any],
    *,
    problem: object,
) -> None:
    """Verify historical bytes before discarding their non-authoritative projection."""

    stable = {key: value for key, value in recording.items() if key != "recording_content_hash"}
    if recording.get("recording_content_hash") != _semantic_hash(stable):
        raise UniversalityContractError("proof_n4_recording_content_hash_mismatch")
    expected = _no_context_generation_recording(problem)
    expected_problem_ref = expected["design_problem_ref"]
    if recording.get("design_problem_ref") != expected_problem_ref:
        raise UniversalityContractError("proof_n4_recording_problem_binding_drift")
    if recording.get("cycle_substrate_context_content_hash") is not None:
        raise UniversalityContractError("proof_n4_recording_context_binding_drift")
    if recording.get("schema_version") == _NO_CONTEXT_N4_RECORDING_SCHEMA_VERSION:
        if dict(recording) != expected:
            raise UniversalityContractError("proof_no_context_recording_drift")
        return
    if recording.get("schema_version") != "policyos.layer3.gy.n10.n4_recording.v1":
        raise UniversalityContractError("proof_no_context_recording_schema_unknown")
    responses = recording.get("responses")
    if not isinstance(responses, list) or not responses:
        raise UniversalityContractError("proof_n4_recording_response_denominator_empty")
    for index, response in enumerate(responses):
        if not isinstance(response, Mapping):
            raise UniversalityContractError(f"proof_n4_recorded_response_invalid:{index}")
        raw = response.get("raw_response")
        recorded_hash = response.get("raw_response_hash")
        if not isinstance(raw, str) or not isinstance(recorded_hash, str):
            raise UniversalityContractError(f"proof_n4_recorded_raw_response_missing:{index}")
        if recorded_hash != _semantic_hash(raw):
            raise UniversalityContractError(f"proof_n4_recorded_raw_response_hash_mismatch:{index}")
        raw_alias = response.get("raw_llm_response")
        if raw_alias is not None and raw_alias != raw:
            raise UniversalityContractError(
                f"proof_n4_recorded_raw_response_alias_mismatch:{index}"
            )


async def _n4_recording_from_journal(
    repo_root: Path,
    *,
    role: str,
    problem: object,
    cycle_substrate_context: object | None,
    journal_path: Path,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> tuple[dict[str, Any], object]:
    """Replay one just-finished live call set before admitting its receipt."""

    if source_context is not None:
        journal_path = source_context.require_workspace_path(journal_path)
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.design_generation import (
        generate_design_candidate_bundle_under_a,
    )
    from polisyos.runtime.quality.design_problem import DesignProblem
    from tools.quality.validation.check_layer3_gy_design_generation_contract import (
        RecordedGenerationReplayClient,
    )

    resolved_problem = DesignProblem.model_validate(problem)
    responses = _n4_responses_from_journal(journal_path)
    seed_recording = {"model_id": PROOF_MODEL_ID, "responses": responses}
    with _temporary_environment(_N4_CAPTURE_ENV):
        organ_run = await generate_design_candidate_bundle_under_a(
            resolved_problem,
            model_id=PROOF_MODEL_ID,
            llm_client=RecordedGenerationReplayClient(seed_recording),
            repo_root=repo_root,
            min_diverse_candidates=3,
            cycle_substrate_context=cycle_substrate_context,
        )
    projection = _n4_owner_projection(organ_run)
    if projection.get("status") != "generated":
        raise UniversalityContractError(
            "proof_n4_owner_generation_not_generated:" + str(projection.get("status"))
        )
    recording: dict[str, Any] = {
        "schema_version": "policyos.layer3.gy.n10.n4_recording.v1",
        "recording_source": "live_gateway_call_journal_replayed_through_n4_owner",
        "role": role,
        "model_id": PROOF_MODEL_ID,
        "design_problem_ref": gy_content_hash(resolved_problem.model_dump(mode="json")),
        "cycle_substrate_context_content_hash": getattr(
            cycle_substrate_context, "content_hash", None
        ),
        "effective_environment": dict(_N4_CAPTURE_ENV),
        "responses": responses,
        "owner_result_projection": projection,
    }
    recording["recording_content_hash"] = _semantic_hash(recording)
    replayed = await _replay_n4_recording(
        repo_root,
        problem=resolved_problem,
        cycle_substrate_context=cycle_substrate_context,
        recording=recording,
    )
    return recording, replayed


def _append_capture_journal(
    repo_root: Path,
    payload: Mapping[str, Any],
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> None:
    """Persist operational intent/result before any authoritative artifact write."""

    path = repo_root / _PROOF_CAPTURE_JOURNAL_DIR / "capture.jsonl"
    _append_jsonl(path, payload, source_context=source_context)


def _append_jsonl(
    path: Path,
    payload: Mapping[str, Any],
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> None:
    """Append one canonical local evidence row without entering contract identity."""

    if source_context is not None:
        path = source_context.require_workspace_path(path)
        source_context.require_workspace_tree(path.parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    if source_context is not None:
        path = source_context.require_workspace_path(path)
        source_context.require_workspace_tree(path.parent)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(_canonical_json(payload) + "\n")


def _capture_journal_has_event(
    repo_root: Path,
    event: str,
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> bool:
    """Return whether the ignored operational journal already records an event."""

    path = repo_root / _PROOF_CAPTURE_JOURNAL_DIR / "capture.jsonl"
    if source_context is not None:
        path = source_context.require_workspace_path(path)
    if not path.is_file():
        return False
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise UniversalityContractError("proof_capture_journal_invalid") from exc
        if isinstance(row, Mapping) and row.get("event") == event:
            return True
    return False


def _local_recording_path(repo_root: Path, *, role: str, kind: str) -> Path:
    """Return the ignored set-accumulation path for one proof role/kind."""

    return repo_root / _PROOF_CAPTURE_JOURNAL_DIR / f"{role}-{kind}-recording.json"


def _write_local_recording(
    path: Path,
    recording: Mapping[str, Any],
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> None:
    """Persist a byte-stable local cache only after owner replay validation."""

    temporary = path.with_suffix(path.suffix + ".tmp")
    if source_context is not None:
        path = source_context.require_workspace_path(path)
        temporary = source_context.require_workspace_path(temporary)
        source_context.require_workspace_tree(path.parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    if source_context is not None:
        path = source_context.require_workspace_path(path)
        temporary = source_context.require_workspace_path(temporary)
        source_context.require_workspace_tree(path.parent)
    temporary.write_text(_canonical_json(recording) + "\n", encoding="utf-8")
    if source_context is not None:
        temporary = source_context.require_workspace_path(temporary)
        path = source_context.require_workspace_path(path)
    temporary.replace(path)
    if source_context is not None:
        source_context.require_workspace_path(path)


def _read_local_recording(
    path: Path,
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> dict[str, Any] | None:
    """Load one prior successful local recording without treating absence as evidence."""

    if source_context is not None:
        path = source_context.require_workspace_path(path)
    if not path.is_file():
        return None
    return _read_json(path)


def _governed_verification_recursive_controller(
    repo_root: Path,
    *,
    expected_problem: object,
    model_id: str,
    cycle_substrate_context: object | None,
    n4_generation_port: object | None,
    state_root: Path,
    sessions_by_node_ref: MutableMapping[str, ConfidenceLedgerSession],
) -> object:
    """Build the real recursive/N6 owners over isolated non-authority N9 state."""

    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.confidence_ledger import (
        ConfidenceLedgerSession,
    )
    from polisyos.runtime.quality.generation_cycle import GenerationCycleController
    from polisyos.runtime.quality.promotion_sequence import (
        CanonicalN9PromotionPort,
        N9DesignProblemBinding,
        confidence_risk_scope_for_problem,
    )
    from polisyos.runtime.quality.recursive_generation_cycle import (
        RecursiveGenerationCycleController,
    )

    expected_problem_ref = gy_content_hash(expected_problem.model_dump(mode="json"))
    owner_root = repo_root.resolve()
    verification_root = state_root.resolve()

    def build_leaf_controller(_node_ref: str, problem: object) -> GenerationCycleController:
        if gy_content_hash(problem.model_dump(mode="json")) != expected_problem_ref:
            raise UniversalityContractError("governed_verification_problem_binding_mismatch")
        binding = N9DesignProblemBinding.from_problem(problem)
        session = ConfidenceLedgerSession._for_verification(
            owner_root,
            risk_scope=confidence_risk_scope_for_problem(binding),
            artifact_store=FileSystemCAS(verification_root / "cas"),
            state_root=verification_root / "state",
        )
        if _node_ref in sessions_by_node_ref:
            raise UniversalityContractError("verification_session_node_ref_duplicate")
        sessions_by_node_ref[_node_ref] = session
        return GenerationCycleController(
            generation_port=n4_generation_port,
            promotion_port=CanonicalN9PromotionPort._for_verification(
                repo_root=owner_root,
                confidence_ledger_session=session,
            ),
            repo_root=owner_root,
            model_id=model_id,
            cycle_substrate_context=cycle_substrate_context,
            authority_scope="contract_testing",
        )

    return RecursiveGenerationCycleController.for_contract_testing(
        cycle_controller_factory=build_leaf_controller,
        repo_root=owner_root,
    )


async def _compile_and_run_verification_recursive_generation_cycle(
    repo_root: Path,
    *,
    raw_request: str,
    context: Mapping[str, object],
    model_name: str,
    compiler_gateway: object,
    controller: object,
    span_support_client: object,
    budget_state: object,
    recursive_budget: object,
    cycle_substrate_context: object | None,
) -> object:
    """Compile and run the explicit contract-testing lane without entering production HTTP."""

    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.http.services.control.generation_cycle import (
        COMPILED_RECURSIVE_GENERATION_CYCLE_SCHEMA_VERSION,
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.http.services.control.nl_pipeline import (
        build_design_problem_from_nl_request,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        revalidate_cycle_substrate_context,
    )
    from polisyos.runtime.quality.design_axes.coupling_composition import (
        derive_recursive_design_graph,
    )

    if getattr(controller, "_authority_scope", None) != "contract_testing":
        raise UniversalityContractError("verification_recursive_controller_scope_invalid")
    problem = await build_design_problem_from_nl_request(
        nl_request=raw_request,
        context=context,
        model_name=model_name,
        gateway_client=compiler_gateway,
        span_support_client=span_support_client,
    )
    if problem.nl_provenance.raw_request != raw_request:
        raise UniversalityContractError("verification_compiler_raw_request_mismatch")
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    if cycle_substrate_context is not None:
        if getattr(cycle_substrate_context, "design_problem_ref", None) != problem_ref:
            raise UniversalityContractError("verification_cycle_substrate_problem_mismatch")
        revalidate_cycle_substrate_context(cycle_substrate_context)
    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    recursive_graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
    )
    recursive_run = await controller.run(
        recursive_graph,
        problems_by_node={root_ref: problem},
        budget_state=budget_state,
        recursive_budget=recursive_budget,
        cycle_substrate_contexts_by_node=(
            {root_ref: cycle_substrate_context} if cycle_substrate_context is not None else None
        ),
    )
    payload = {
        "schema_version": COMPILED_RECURSIVE_GENERATION_CYCLE_SCHEMA_VERSION,
        "design_problem_ref": problem_ref,
        "design_problem": problem.model_dump(mode="json"),
        "cycle_substrate_context_ref": (
            getattr(cycle_substrate_context, "content_hash", None)
            if cycle_substrate_context is not None
            else None
        ),
        "recursive_run": recursive_run.model_dump(mode="json", exclude={"leaf_nodes"}),
    }
    return CompiledRecursiveGenerationCycleRun.model_validate(
        {**payload, "content_hash": gy_content_hash(payload)}
    )


def _depth_compiled_receipt_comparison_proofs(
    compiled: object,
    *,
    sessions_by_node_ref: Mapping[str, ConfidenceLedgerSession],
    repo_root: Path,
) -> tuple[object, ...]:
    """Prove every compiled receipt through its live verification-session owner."""

    recursive_run = getattr(compiled, "recursive_run", None)
    nodes = tuple(getattr(recursive_run, "nodes", ()) or ())
    node_refs = {str(getattr(node, "node_ref", "")) for node in nodes}
    if not node_refs or node_refs != set(sessions_by_node_ref):
        raise UniversalityContractError("verification_session_node_denominator_mismatch")
    proofs: list[object] = []
    for node in nodes:
        node_ref = str(getattr(node, "node_ref", ""))
        cycle_run = getattr(node, "cycle_run", None)
        if cycle_run is None:
            raise UniversalityContractError("verification_receipt_cycle_run_missing")
        summaries = {summary.candidate_id: summary for summary in cycle_run.candidate_summaries}
        for receipt_payload in cycle_run.promotion_port.receipts:
            receipt = CanonicalPromotionReceipt.model_validate(receipt_payload)
            summary = summaries.get(receipt.candidate_id)
            if summary is None:
                raise UniversalityContractError(
                    "verification_receipt_candidate_owner_binding_missing"
                )
            proofs.append(
                prove_canonical_promotion_receipt_for_comparison(
                    receipt,
                    repo_root=repo_root,
                    confidence_ledger_session=sessions_by_node_ref[node_ref],
                    candidate_summary=summary,
                    value_receipt=summary.value_receipt,
                )
            )
    return tuple(proofs)


_CONTROLLED_RECORDING_REQUIRED_FIELDS = frozenset(
    {
        "compiled_run",
        "compiled_run_content_hash",
        "compiler_recording",
        "cycle_substrate_context_content_hash",
        "design_problem_ref",
        "n4_recording",
        "recording_content_hash",
        "role",
        "schema_version",
    }
)
_CONTROLLED_RECORDING_OPTIONAL_FIELDS = frozenset(
    {
        "authority_source_admission",
        "authority_source_migration_receipt",
        "historical_context_rebind_receipt",
    }
)
_CONTROLLED_RECORDING_ADMISSION_COMPARISON_IDENTITIES = frozenset(
    {
        "admission_content_hash",
        "compiled_run_content_hash",
        "controlled_recording_base_content_hash",
        "migration_receipt_content_hash",
    }
)
_CONTROLLED_RECORDING_MIGRATION_COMPARISON_IDENTITIES = frozenset(
    {
        "receipt_content_hash",
        "replayed_compiled_run_content_hash",
        "replayed_recording_content_hash_before_receipt",
    }
)


def _validated_controlled_recording_payload(
    value: Mapping[str, object],
    *,
    role: str | None = None,
) -> tuple[dict[str, Any], object]:
    """Strictly validate one complete v2 controlled-recording custody object."""

    from polisyos.runtime.http.services.control.generation_cycle import (
        CompiledRecursiveGenerationCycleRun,
    )

    payload = copy.deepcopy(dict(value))
    keys = frozenset(payload)
    if not keys >= _CONTROLLED_RECORDING_REQUIRED_FIELDS or not keys <= (
        _CONTROLLED_RECORDING_REQUIRED_FIELDS | _CONTROLLED_RECORDING_OPTIONAL_FIELDS
    ):
        raise ValueError("controlled_recording_typed_payload_shape_invalid")
    if payload.get("schema_version") != _DOMAIN_RUN_RECORDING_SCHEMA_VERSION:
        raise ValueError("controlled_recording_schema_version_invalid")
    recorded_role = payload.get("role")
    if recorded_role not in PLAIN_LANGUAGE_PROOF_REQUESTS or (
        role is not None and recorded_role != role
    ):
        raise ValueError("controlled_recording_role_invalid")
    if "authority_source_migration_receipt" in payload and (
        "authority_source_admission" not in payload
    ):
        raise ValueError("controlled_recording_migration_without_admission")
    stable = {key: item for key, item in payload.items() if key != "recording_content_hash"}
    if payload.get("recording_content_hash") != _semantic_hash(stable):
        raise ValueError("controlled_recording_content_hash_invalid")
    try:
        compiled = CompiledRecursiveGenerationCycleRun.model_validate(payload.get("compiled_run"))
    except ValidationError as exc:
        raise ValueError("controlled_recording_compiled_run_invalid") from exc
    if compiled.content_hash != payload.get("compiled_run_content_hash"):
        raise ValueError("controlled_recording_compiled_run_binding_invalid")
    if compiled.design_problem_ref != payload.get("design_problem_ref"):
        raise ValueError("controlled_recording_design_problem_binding_invalid")
    return payload, compiled


def _controlled_recording_receipt_blocks(
    value: Mapping[str, object],
    *,
    role: str | None = None,
) -> tuple[tuple[str, dict[str, Any]], ...]:
    """Return every typed promotion receipt and its compiled-run JSON pointer."""

    payload, compiled = _validated_controlled_recording_payload(value, role=role)
    recursive_payload = _mapping(_mapping(payload["compiled_run"]).get("recursive_run"))
    node_payloads = _mappings(recursive_payload.get("nodes"))
    typed_nodes = tuple(getattr(compiled.recursive_run, "nodes", ()))
    if len(node_payloads) != len(typed_nodes):  # pragma: no cover - strict owner
        raise ValueError("controlled_recording_node_denominator_invalid")
    blocks: list[tuple[str, dict[str, Any]]] = []
    for node_index, (node_payload, typed_node) in enumerate(
        zip(node_payloads, typed_nodes, strict=True)
    ):
        typed_cycle = getattr(typed_node, "cycle_run", None)
        raw_cycle = node_payload.get("cycle_run")
        if typed_cycle is None:
            if raw_cycle is not None:  # pragma: no cover - strict owner
                raise ValueError("controlled_recording_cycle_run_shape_invalid")
            continue
        cycle_payload = _mapping(raw_cycle)
        promotion_payload = _mapping(cycle_payload.get("promotion_port"))
        receipt_payloads = _mappings(promotion_payload.get("receipts"))
        typed_receipts = tuple(typed_cycle.promotion_port.receipts)
        if len(receipt_payloads) != len(typed_receipts):  # pragma: no cover
            raise ValueError("controlled_recording_receipt_denominator_invalid")
        for receipt_index, receipt_payload in enumerate(receipt_payloads):
            parse_canonical_promotion_history_receipt(receipt_payload)
            pointer = (
                f"/recursive_run/nodes/{node_index}/cycle_run/"
                f"promotion_port/receipts/{receipt_index}"
            )
            blocks.append((pointer, receipt_payload))
    if not blocks:
        raise ValueError("controlled_recording_receipt_denominator_empty")
    return tuple(blocks)


def _validated_controlled_recording_summary_projections(
    payload: Mapping[str, object],
    *,
    receipt_count: int,
    require_admission: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Bind embedded verification summaries to their complete receipt parent."""

    compiled_projection = _compiled_authority_source_projection(payload.get("compiled_run"))
    controlled_issues = _controlled_authority_source_projection_issues(compiled_projection)
    compiled_summaries = _mappings(compiled_projection.get("promotions"))
    if (
        controlled_issues
        or sum(int(summary.get("receipt_count") or 0) for summary in compiled_summaries)
        != receipt_count
    ):
        raise ValueError("controlled_recording_summary_receipt_binding_invalid")

    admission = _mapping(payload.get("authority_source_admission"))
    if not admission:
        if require_admission:
            raise ValueError("controlled_recording_summary_admission_missing")
        return None, None
    admission_projection = _mapping(admission.get("authority_projection"))
    if admission_projection != compiled_projection:
        raise ValueError("controlled_recording_summary_admission_binding_invalid")

    migration = _mapping(payload.get("authority_source_migration_receipt"))
    replayed_projection: dict[str, Any] | None = None
    if migration:
        replayed_projection = _mapping(migration.get("replayed_authority_projection"))
        if replayed_projection != compiled_projection:
            raise ValueError("controlled_recording_summary_migration_binding_invalid")
    return admission_projection, replayed_projection


def _project_controlled_recording_authority_envelopes(
    payload: dict[str, Any],
    *,
    receipt_count: int,
) -> None:
    """Remove only receipt-bound non-authority summaries and dependent identities."""

    admission_projection, replayed_projection = _validated_controlled_recording_summary_projections(
        payload,
        receipt_count=receipt_count,
    )
    if admission_projection is None:
        return
    admission = _mapping(payload.get("authority_source_admission"))
    admission_projection.pop("promotions", None)
    admission["authority_projection"] = admission_projection
    for field in _CONTROLLED_RECORDING_ADMISSION_COMPARISON_IDENTITIES:
        admission.pop(field, None)
    payload["authority_source_admission"] = admission

    migration = _mapping(payload.get("authority_source_migration_receipt"))
    if migration and replayed_projection is not None:
        replayed_projection.pop("promotions", None)
        migration["replayed_authority_projection"] = replayed_projection
        for field in _CONTROLLED_RECORDING_MIGRATION_COMPARISON_IDENTITIES:
            migration.pop(field, None)
        payload["authority_source_migration_receipt"] = migration


def _controlled_recording_semantic_projection(
    value: Mapping[str, object],
    *,
    receipt_projector: Callable[[Mapping[str, object]], dict[str, Any]],
) -> dict[str, Any]:
    """Project a typed recording while retaining every governing owner field."""

    payload, _ = _validated_controlled_recording_payload(value)
    receipt_count = len(_controlled_recording_receipt_blocks(payload))
    _project_controlled_recording_authority_envelopes(
        payload,
        receipt_count=receipt_count,
    )
    compiled_payload = _mapping(payload["compiled_run"])
    recursive_payload = _mapping(compiled_payload["recursive_run"])
    nodes = _mappings(recursive_payload["nodes"])
    for node in nodes:
        cycle_payload = node.get("cycle_run")
        if cycle_payload is None:
            continue
        cycle = _mapping(cycle_payload)
        promotion = _mapping(cycle["promotion_port"])
        promotion["receipts"] = [
            receipt_projector(receipt) for receipt in _mappings(promotion["receipts"])
        ]
        cycle["promotion_port"] = promotion
        node["cycle_run"] = cycle
    recursive_payload["nodes"] = nodes
    recursive_payload.pop("content_hash", None)
    compiled_payload["recursive_run"] = recursive_payload
    compiled_payload.pop("content_hash", None)
    payload["compiled_run"] = compiled_payload
    payload.pop("compiled_run_content_hash", None)
    payload.pop("recording_content_hash", None)
    projected = strip_gy_volatile_fields(payload)
    if not isinstance(projected, dict):  # pragma: no cover - mapping input
        raise ValueError("controlled_recording_projection_mapping_required")
    return projected


def _controlled_recording_history_semantic_projection(
    value: Mapping[str, object],
) -> dict[str, Any]:
    """Project exact v1 recordings whose nested receipts are historical v3."""

    return _controlled_recording_semantic_projection(
        value,
        receipt_projector=(
            CANONICAL_PROMOTION_VERIFICATION_COMPARISON_HISTORY_OWNER_RULE.projector
        ),
    )


def _controlled_recording_verification_semantic_projection(
    value: Mapping[str, object],
) -> dict[str, Any]:
    """Project current v2 recordings whose nested receipts carry the OWR fact."""

    return _controlled_recording_semantic_projection(
        value,
        receipt_projector=canonical_promotion_receipt_semantic_projection,
    )


def _rehash_controlled_recording_after_comparison_migration(
    value: Mapping[str, object],
) -> dict[str, Any]:
    """Rebind enclosing custody identities after adding semantic receipt lineage."""

    from polisyos.pdc import gy_artifact_self_identity_projection, gy_content_hash

    payload = copy.deepcopy(dict(value))
    compiled = _mapping(payload.get("compiled_run"))
    recursive = _mapping(compiled.get("recursive_run"))
    recursive["content_hash"] = gy_content_hash(gy_artifact_self_identity_projection(recursive))
    compiled["recursive_run"] = recursive
    compiled["content_hash"] = gy_content_hash(gy_artifact_self_identity_projection(compiled))
    payload["compiled_run"] = compiled
    payload["compiled_run_content_hash"] = compiled["content_hash"]
    payload["recording_content_hash"] = _semantic_hash(
        {key: item for key, item in payload.items() if key != "recording_content_hash"}
    )
    _validated_controlled_recording_payload(payload)
    return payload


_DEPTH_CONTROLLED_RECORDING_COMPARISON_HISTORY_OWNER_RULE = GyComparisonOwnerRule(
    projector=_controlled_recording_history_semantic_projection,
    action="project",
    predicate_provenance="recomputed",
)


_DEPTH_CONTROLLED_RECORDING_COMPARISON_OWNER_RULE = GyComparisonOwnerRule(
    projector=_controlled_recording_verification_semantic_projection,
    action="project",
    predicate_provenance="recomputed",
)


def _admit_controlled_recording_for_comparison(
    source_recording: Mapping[str, object],
    *,
    role: str,
    receipt_proofs: tuple[object, ...],
    aligned_recording: Mapping[str, object] | None = None,
) -> GyComparisonAdmission:
    """Bind one root recording only after every live receipt owner admitted it."""

    source_payload, _ = _validated_controlled_recording_payload(
        source_recording,
        role=role,
    )
    source_blocks = _controlled_recording_receipt_blocks(
        source_payload,
        role=role,
    )
    _validated_controlled_recording_summary_projections(
        source_payload,
        receipt_count=len(source_blocks),
    )
    receipt_admissions = tuple(
        canonical_promotion_comparison_admission_from_proof(proof) for proof in receipt_proofs
    )
    try:
        receipt_plan = build_gy_comparison_projection_plan(
            source_payload["compiled_run"],
            admissions=receipt_admissions,
        )
    except ValueError as exc:
        raise ValueError("controlled_recording_receipt_admission_denominator_invalid") from exc
    expected_manifest = [
        {
            "action": CANONICAL_PROMOTION_VERIFICATION_COMPARISON_OWNER_RULE.action,
            "json_pointer": pointer,
            "owner_rule": CANONICAL_PROMOTION_VERIFICATION_COMPARISON_RULE,
            "predicate_provenance": (
                CANONICAL_PROMOTION_VERIFICATION_COMPARISON_OWNER_RULE.predicate_provenance
            ),
        }
        for pointer, _ in source_blocks
    ]
    if receipt_plan.manifest != expected_manifest:
        raise ValueError("controlled_recording_receipt_admission_denominator_invalid")
    source_projection = _controlled_recording_verification_semantic_projection(
        _without_authority_source_migration_receipt(source_payload)
    )

    aligned_payload = source_payload
    if aligned_recording is not None:
        aligned_payload, _ = _validated_controlled_recording_payload(
            aligned_recording,
            role=role,
        )
        aligned_blocks = _controlled_recording_receipt_blocks(
            aligned_payload,
            role=role,
        )
        _validated_controlled_recording_summary_projections(
            aligned_payload,
            receipt_count=len(aligned_blocks),
        )
        if tuple(pointer for pointer, _ in aligned_blocks) != tuple(
            pointer for pointer, _ in source_blocks
        ):
            raise ValueError("controlled_recording_receipt_path_denominator_invalid")
        migrated_compiled = receipt_plan.migrate_admitted_blocks(
            aligned_payload["compiled_run"],
            source_payload["compiled_run"],
        )
        if not isinstance(migrated_compiled, Mapping):
            raise ValueError("controlled_recording_compiled_migration_invalid")
        if migrated_compiled != aligned_payload["compiled_run"]:
            aligned_payload["compiled_run"] = copy.deepcopy(dict(migrated_compiled))
            aligned_payload = _rehash_controlled_recording_after_comparison_migration(
                aligned_payload
            )
        aligned_projection = _controlled_recording_verification_semantic_projection(
            _without_authority_source_migration_receipt(aligned_payload)
        )
        if source_projection != aligned_projection:
            raise ValueError("controlled_recording_semantic_projection_mismatch")

    # A full aligned target may retain separately validated authority envelopes;
    # those remain governing in the outer artifact projection.
    _controlled_recording_verification_semantic_projection(aligned_payload)

    def migrate_legacy_recording(
        previous: Mapping[str, object],
        current: Mapping[str, object],
    ) -> Mapping[str, object]:
        """Upgrade nested receipts through their owner proofs and rebind custody."""

        try:
            previous_payload, _ = _validated_controlled_recording_payload(
                previous,
                role=role,
            )
            current_payload, _ = _validated_controlled_recording_payload(
                current,
                role=role,
            )
            if current_payload != aligned_payload:
                raise ValueError("controlled_recording_aligned_current_drift")
            migrated_compiled = receipt_plan.migrate_admitted_blocks(
                previous_payload["compiled_run"],
                source_payload["compiled_run"],
            )
            if not isinstance(migrated_compiled, Mapping):
                raise ValueError("controlled_recording_compiled_migration_invalid")
            migrated = copy.deepcopy(previous_payload)
            migrated["compiled_run"] = copy.deepcopy(dict(migrated_compiled))
            migrated = _rehash_controlled_recording_after_comparison_migration(migrated)
            if _controlled_recording_verification_semantic_projection(
                migrated
            ) != _controlled_recording_verification_semantic_projection(aligned_payload):
                raise ValueError("controlled_recording_migrated_projection_drift")
            return migrated
        except (TypeError, ValueError) as exc:
            raise ValueError("controlled_recording_legacy_comparison_semantic_mismatch") from exc

    return GyComparisonAdmission(
        owner_rule=_DEPTH_CONTROLLED_RECORDING_COMPARISON_RULE,
        source_content_hash=gy_recorded_content_hash(aligned_payload),
        projector=_controlled_recording_verification_semantic_projection,
        action=_DEPTH_CONTROLLED_RECORDING_COMPARISON_OWNER_RULE.action,
        predicate_provenance=(
            _DEPTH_CONTROLLED_RECORDING_COMPARISON_OWNER_RULE.predicate_provenance
        ),
        legacy_migrator=migrate_legacy_recording,
    )


def _reconcile_controlled_recording(
    frozen: Mapping[str, object],
    live: Mapping[str, object],
    *,
    comparison_plan: GyComparisonProjectionPlan,
    role: str,
    admission_arm: str,
) -> dict[str, Any]:
    """Reconcile a controlled replay through its root producer admission."""

    try:
        reconciled = reconcile_gy_comparison_projection(
            frozen,
            live,
            comparison_plan=comparison_plan,
            recording_role=role,
            admission_arm=admission_arm,
        )
    except GyOperationalReconciliationError as exc:
        raise UniversalityContractError(
            "authority_source_controlled_replay_recording_drift:" + str(exc),
            replay_drift=exc,
        ) from exc
    if not isinstance(reconciled, dict):  # pragma: no cover - mapping inputs
        raise UniversalityContractError("authority_source_controlled_replay_projection_invalid")
    return reconciled


def _depth_summary_integrity_projection(value: Mapping[str, object]) -> dict[str, object]:
    """Return a full summary copy; live admission decides its exclusion."""

    if not _depth_verification_summary_shape_valid(value):
        raise ValueError("depth_verification_summary_shape_invalid")
    return {str(key): item for key, item in value.items()}


_DEPTH_PROMOTION_SUMMARY_COMPARISON_OWNER_RULE = GyComparisonOwnerRule(
    projector=_depth_summary_integrity_projection,
    action="exclude",
    predicate_provenance="independently_reconciled",
)


def _depth_summary_comparison_admissions(
    payload: Mapping[str, Any],
    *,
    receipt_counts_by_role: Mapping[str, int],
) -> tuple[GyComparisonAdmission, ...]:
    """Bind stage summaries after each recording root owns its embedded copies."""

    admissions: list[GyComparisonAdmission] = []
    domain_runs = _mapping(payload.get("domain_runs"))
    recordings = _mapping(payload.get("proof_recordings"))
    for role in PLAIN_LANGUAGE_PROOF_REQUESTS:
        receipt_count = receipt_counts_by_role.get(role, 0)
        recording = _mapping(recordings.get(role))
        try:
            compiled_projection = _compiled_authority_source_projection(
                recording.get("compiled_run")
            )
            compiled_summaries = _mappings(compiled_projection.get("promotions"))
            if (
                sum(int(summary.get("receipt_count") or 0) for summary in compiled_summaries)
                != receipt_count
            ):
                raise UniversalityContractError("depth_summary_receipt_denominator_mismatch")
            _validated_controlled_recording_summary_projections(
                recording,
                receipt_count=receipt_count,
                require_admission=True,
            )
        except UniversalityContractError:
            raise
        except ValueError as exc:
            raise UniversalityContractError("depth_summary_parent_receipt_binding_invalid") from exc
        stage_summary = _mapping(
            _mapping(_mapping(domain_runs.get(role)).get("stage_trace")).get("promotion")
        )
        if (
            sum(int(row.get("receipt_count") or 0) for row in compiled_summaries) != receipt_count
            or int(stage_summary.get("receipt_count") or 0) != receipt_count
        ):
            raise UniversalityContractError("depth_summary_receipt_denominator_mismatch")
        if not _depth_verification_summary_shape_valid(stage_summary):
            raise UniversalityContractError("depth_verification_summary_shape_invalid")
        admissions.append(
            GyComparisonAdmission(
                owner_rule=_DEPTH_PROMOTION_SUMMARY_COMPARISON_RULE,
                source_content_hash=gy_recorded_content_hash(stage_summary),
                projector=_depth_summary_integrity_projection,
                action=_DEPTH_PROMOTION_SUMMARY_COMPARISON_OWNER_RULE.action,
                predicate_provenance=(
                    _DEPTH_PROMOTION_SUMMARY_COMPARISON_OWNER_RULE.predicate_provenance
                ),
            )
        )
    return tuple(admissions)


async def _capture_domain_run(
    repo_root: Path,
    *,
    role: str,
    compiler_recording: Mapping[str, Any],
    problem: object,
    source_context: CandidateSubstrateSourceContext | None = None,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    """Run one compiled problem through the production recursive/cycle owners."""

    from polisyos.runtime.quality.recursive_generation_cycle import (
        RecursiveCycleBudget,
    )
    from polisyos.scientist.orchestration.engine.budget import (
        BudgetLimit,
        BudgetState,
    )

    context = _cycle_context_for_problem(
        repo_root,
        problem=problem,
        source_context=source_context,
    )
    replay = _ReplayGateway(compiler_recording)
    span_replay = _ReplayGateway(
        {
            "schema_version": compiler_recording.get("schema_version"),
            "model_ids": [str(compiler_recording.get("span_model_id") or "")],
            "calls": _mappings(compiler_recording.get("span_calls")),
        }
    )
    journal_root = workspace_root.resolve() if workspace_root is not None else repo_root.resolve()
    journal_path = journal_root / _PROOF_CAPTURE_JOURNAL_DIR / f"{role}-n4.jsonl"
    if source_context is not None:
        journal_path = source_context.require_workspace_path(journal_path)
        source_context.require_workspace_tree(journal_path.parent)
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    if source_context is not None:
        journal_path = source_context.require_workspace_path(journal_path)
        source_context.require_workspace_tree(journal_path.parent)
    journal_path.unlink(missing_ok=True)
    _append_capture_journal(
        journal_root,
        {
            "event": "domain_run_started",
            "role": role,
            "raw_request_content_hash": compiler_recording.get("raw_request_content_hash"),
            "cycle_substrate_context_content_hash": getattr(context, "content_hash", None),
            "artifact_write": "not_started",
        },
        source_context=source_context,
    )
    with (
        TemporaryDirectory(
            prefix=f"gy-depth-n-{role}-n9-verification-",
            dir=journal_root if source_context is not None else None,
        ) as temp_dir,
        _temporary_environment(
            {**_N4_CAPTURE_ENV, "POLISYOS_N4_CALL_JOURNAL_PATH": str(journal_path)}
        ),
    ):
        state_root = Path(temp_dir)
        if source_context is not None:
            state_root = source_context.require_workspace_tree(state_root)
            source_context.require_workspace_path(state_root / "cas")
            source_context.require_workspace_path(state_root / "state")
        controller = _governed_verification_recursive_controller(
            repo_root,
            expected_problem=problem,
            model_id=PROOF_MODEL_ID,
            cycle_substrate_context=context,
            n4_generation_port=None,
            state_root=state_root,
            sessions_by_node_ref={},
        )
        compiled = await _compile_and_run_verification_recursive_generation_cycle(
            repo_root,
            raw_request=str(compiler_recording.get("raw_request") or ""),
            context=_mapping(compiler_recording.get("context")),
            model_name=str(compiler_recording.get("model_id") or ""),
            compiler_gateway=replay,
            controller=controller,
            span_support_client=span_replay,
            budget_state=BudgetState(
                limits={"run": BudgetLimit(key="run", max_usd=Decimal("5.0"))}
            ),
            recursive_budget=RecursiveCycleBudget(
                max_depth=0,
                max_nodes=1,
                min_cycles_per_leaf=1,
                max_cycles_per_leaf=1,
            ),
            cycle_substrate_context=context,
        )
    replay.assert_exhausted()
    span_replay.assert_exhausted()
    if context is None:
        _assert_no_context_cycle_binding(compiled)
        n4_recording = _no_context_generation_recording(compiled.design_problem)
    else:
        n4_recording, organ_run = await _n4_recording_from_journal(
            repo_root,
            role=role,
            problem=compiled.design_problem,
            cycle_substrate_context=context,
            journal_path=journal_path,
            source_context=source_context,
        )
        _assert_n4_cycle_binding(compiled, organ_run)
    recording = _domain_run_recording(
        role=role,
        compiler_recording=compiler_recording,
        n4_recording=n4_recording,
        cycle_substrate_context=context,
        compiled=compiled,
    )
    _append_capture_journal(
        journal_root,
        {
            "event": "domain_run_completed",
            "role": role,
            "recording_content_hash": recording["recording_content_hash"],
            "compiled_run_content_hash": compiled.content_hash,
            "artifact_write": "not_started",
        },
        source_context=source_context,
    )
    return recording


def _assert_n4_cycle_binding(compiled: object, organ_run: object) -> None:
    """Require the production cycle denominator to equal the replayed live N4 result."""

    result = getattr(organ_run, "result", None)
    if result is None or getattr(result, "status", None) != "generated":
        raise UniversalityContractError("proof_n4_result_not_generated")
    expected_ids = {
        str(candidate.candidate_id) for candidate in getattr(result, "candidates", ()) or ()
    }
    for disposition in getattr(result, "grounding_dispositions", ()) or ():
        if str(getattr(disposition, "disposition", "")) == "shadow_bound":
            continue
        candidate_id = str(
            getattr(disposition, "candidate_id", None) or getattr(disposition, "proposal_id", "")
        )
        if candidate_id:
            expected_ids.add(candidate_id)
    recursive_run = getattr(compiled, "recursive_run", None)
    nodes = tuple(getattr(recursive_run, "nodes", ()) or ())
    if len(nodes) != 1 or getattr(nodes[0], "cycle_run", None) is None:
        raise UniversalityContractError("proof_recursive_leaf_denominator_invalid")
    cycles = tuple(nodes[0].cycle_run.cycles)
    if len(cycles) != 1 or set(cycles[0].candidate_ids) != expected_ids:
        raise UniversalityContractError("proof_cycle_n4_candidate_denominator_mismatch")


def _single_leaf_cycle_run(compiled: object) -> object:
    """Return the single proof leaf after checking the frozen proof denominator."""

    recursive_run = getattr(compiled, "recursive_run", None)
    nodes = tuple(getattr(recursive_run, "nodes", ()) or ())
    if len(nodes) != 1 or getattr(nodes[0], "cycle_run", None) is None:
        raise UniversalityContractError("proof_recursive_leaf_denominator_invalid")
    cycle_run = nodes[0].cycle_run
    cycles = tuple(getattr(cycle_run, "cycles", ()) or ())
    if len(cycles) != 1:
        raise UniversalityContractError("domain_run_cycle_denominator_invalid")
    return cycle_run


def _assert_no_context_cycle_binding(compiled: object) -> None:
    """Require the U4 path to use only problem grammar and remain non-authoritative."""

    cycle_run = _single_leaf_cycle_run(compiled)
    cycle = cycle_run.cycles[0]
    levers = tuple(compiled.design_problem.candidate_lever_space.candidate_levers)
    candidate_ids = tuple(cycle.candidate_ids)
    summaries = tuple(cycle_run.candidate_summaries)
    if len(candidate_ids) != len(levers) or not candidate_ids:
        raise UniversalityContractError("proof_no_context_problem_lever_denominator_mismatch")
    if {summary.candidate_id for summary in summaries} != set(candidate_ids):
        raise UniversalityContractError("proof_no_context_candidate_summary_denominator_mismatch")
    if any(summary.generation_channel != "grammar_fallback" for summary in summaries):
        raise UniversalityContractError("proof_no_context_n4_authority_survived")
    if tuple(cycle_run.fronts.decision.candidate_ids):
        raise UniversalityContractError("proof_no_context_candidate_promoted")
    if tuple(cycle_run.promotion_port.certified_candidate_ids):
        raise UniversalityContractError("proof_no_context_candidate_certified")
    if cycle.grounding.status != "grounding_unavailable":
        raise UniversalityContractError("proof_no_context_grounding_authority_minted")


def _no_context_generation_projection(compiled: object) -> dict[str, Any]:
    """Project live grammar-fallback candidates from the compiled problem only."""

    _assert_no_context_cycle_binding(compiled)
    cycle_run = _single_leaf_cycle_run(compiled)
    cycle = cycle_run.cycles[0]
    summaries = {summary.candidate_id: summary for summary in cycle_run.candidate_summaries}
    levers = tuple(compiled.design_problem.candidate_lever_space.candidate_levers)
    proposed = []
    for candidate_id, lever in zip(cycle.candidate_ids, levers, strict=True):
        summary = summaries[candidate_id]
        proposed.append(
            {
                "proposal_id": candidate_id,
                "operator_kind": str(lever.operator_kind),
                "raw_candidate_hash": summary.content_hash,
            }
        )
    return {
        "status": "cycle_substrate_context_unavailable",
        "generation_owner": ("polisyos.runtime.quality.generation_cycle.GenerationCycleController"),
        "generation_channel": "grammar_fallback",
        "lever_space_prompt_slice_content_hash": None,
        "prompt_slice_operator_kinds": [],
        "proposed_interventions": proposed,
        "grounding_dispositions": [],
    }


def _domain_run_recording(
    *,
    role: str,
    compiler_recording: Mapping[str, Any],
    n4_recording: Mapping[str, Any],
    cycle_substrate_context: object | None,
    compiled: object,
    attach_controlled_admission: bool = True,
) -> dict[str, Any]:
    """Bind one current compiled run to its canonical replay evidence."""

    from polisyos.pdc import gy_content_hash

    recording: dict[str, Any] = {
        "schema_version": _DOMAIN_RUN_RECORDING_SCHEMA_VERSION,
        "role": role,
        "compiler_recording": copy.deepcopy(dict(compiler_recording)),
        "n4_recording": copy.deepcopy(dict(n4_recording)),
        "cycle_substrate_context_content_hash": getattr(
            cycle_substrate_context, "content_hash", None
        ),
        "compiled_run": compiled.model_dump(mode="json"),
        "compiled_run_content_hash": compiled.content_hash,
        "design_problem_ref": gy_content_hash(compiled.design_problem.model_dump(mode="json")),
    }
    recording["recording_content_hash"] = _semantic_hash(recording)
    if attach_controlled_admission:
        recording["authority_source_admission"] = _build_authority_source_admission(
            recording,
            admission_kind="controlled_at_capture",
            expected_role=role,
        )
        recording["recording_content_hash"] = _semantic_hash(
            {key: value for key, value in recording.items() if key != "recording_content_hash"}
        )
    return recording


def _refresh_domain_run_recording(
    recording: Mapping[str, Any],
    *,
    n4_recording: Mapping[str, Any],
    cycle_substrate_context: object | None,
    compiled: object,
) -> dict[str, Any]:
    """Replace a historical compiled envelope with the current controlled replay."""

    return _domain_run_recording(
        role=str(recording.get("role") or ""),
        compiler_recording=_mapping(recording.get("compiler_recording")),
        n4_recording=n4_recording,
        cycle_substrate_context=cycle_substrate_context,
        compiled=compiled,
        attach_controlled_admission=False,
    )


def _without_authority_source_migration_receipt(
    recording: Mapping[str, Any],
) -> dict[str, Any]:
    """Return the content-bound current recording before its migration link."""

    current = _authority_source_recording_base(recording)
    current["recording_content_hash"] = _semantic_hash(current)
    return current


async def _capture_proof_recordings(
    repo_root: Path,
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
    compiler_model_plan: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run the serial proof lane under its explicit long-call envelope."""

    with _temporary_environment(_PROOF_COMPILER_CAPTURE_ENV):
        return await _capture_proof_recordings_configured(
            repo_root,
            source_context=source_context,
            compiler_model_plan=compiler_model_plan,
        )


async def _capture_proof_recordings_configured(
    repo_root: Path,
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
    compiler_model_plan: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Accumulate compiler evidence, then execute one resumable cold closeout."""

    recording_root = _capture_workspace_root(repo_root, source_context)
    _require_capture_workspace_sinks(recording_root, source_context)
    model_plan = _effective_compiler_model_plan(compiler_model_plan)
    explicit_model_plan = compiler_model_plan is not None
    from polisyos.runtime.quality.design_problem import DesignProblemAuthorityError
    from polisyos.scientist.orchestration.llm.factory import (
        create_traced_gateway_client,
    )
    from polisyos.scientist.validation.citation_faithfulness import (
        SPAN_SUPPORT_GATEWAY_MODEL_ID,
    )

    def append_capture_journal(payload: Mapping[str, Any]) -> None:
        _append_capture_journal(recording_root, payload, source_context=source_context)

    append_capture_journal(
        {
            "event": "proof_capture_pipeline_started",
            "roles": list(PLAIN_LANGUAGE_PROOF_REQUESTS),
            "compiler_model_plan": list(model_plan),
            "compiler_model_plan_source": "explicit_caller"
            if explicit_model_plan
            else "configured_default",
            "n4_model_id": PROOF_MODEL_ID,
            "artifact_write": "not_started",
        },
    )
    compiled: dict[str, tuple[object, dict[str, Any]]] = {}
    journal_path = recording_root / _PROOF_CAPTURE_JOURNAL_DIR / "capture.jsonl"
    for role, raw_request in PLAIN_LANGUAGE_PROOF_REQUESTS.items():
        cache_path = _local_recording_path(
            recording_root,
            role=role,
            kind="compiler",
        )
        cached = _read_local_recording(cache_path, source_context=source_context)
        if cached is not None:
            if cached.get("role") != role or cached.get("raw_request") != raw_request:
                raise UniversalityContractError(f"compiler_local_cache_identity_mismatch:{role}")
            if cached.get("model_id") not in model_plan:
                raise UniversalityContractError(
                    f"compiler_local_cache_model_identity_mismatch:{role}"
                )
            if explicit_model_plan and (
                cached.get("schema_version") != _COMPILER_RECORDING_SCHEMA_VERSION
                or _current_compiler_recording_issues(cached, role=role)
            ):
                raise UniversalityContractError(
                    f"compiler_local_cache_current_recording_invalid:{role}"
                )
            problem = await _replay_compiler_recording(cached)
            compiled[role] = (problem, cached)
            append_capture_journal(
                {
                    "event": "compiler_local_recording_reused",
                    "role": role,
                    "model_id": cached.get("model_id"),
                    "recording_content_hash": cached.get("recording_content_hash"),
                },
            )
            continue

        for model_id in model_plan:
            append_capture_journal(
                {
                    "event": "compiler_capture_attempt_started",
                    "role": role,
                    "model_id": model_id,
                    "artifact_write": "not_started",
                },
            )
            inner = create_traced_gateway_client(
                model_name=model_id,
                run_id=f"gy_n10_stage4_plain_language_compiler_{role}",
                model_variant_id="gy-n10-stage4",
            )
            if inner is None:
                append_capture_journal(
                    {
                        "event": "compiler_capture_attempt_refused",
                        "role": role,
                        "model_id": model_id,
                        "error_code": "proof_compiler_gateway_unavailable",
                    },
                )
                continue
            gateway = _RecordingGateway(
                inner,
                journal_path=journal_path,
                journal_context={"role": role, "model_id": model_id},
                source_context=source_context,
            )
            span_gateway = _FreshRecordingSpanGateway(
                model_id=SPAN_SUPPORT_GATEWAY_MODEL_ID,
                journal_path=journal_path,
                journal_context={
                    "role": role,
                    "compiler_model_id": model_id,
                },
                source_context=source_context,
            )
            try:
                problem, recording = await _capture_compiler_recording(
                    role=role,
                    raw_request=raw_request,
                    model_id=model_id,
                    gateway=gateway,
                    span_gateway=span_gateway,
                )
            except DesignProblemAuthorityError as exc:
                append_capture_journal(
                    {
                        "event": "compiler_capture_attempt_refused",
                        "role": role,
                        "model_id": model_id,
                        "error_code": exc.code,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    },
                )
            except RuntimeError as exc:
                append_capture_journal(
                    {
                        "event": "compiler_capture_attempt_refused",
                        "role": role,
                        "model_id": model_id,
                        "error_code": "proof_compiler_gateway_failed",
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    },
                )
            else:
                _write_local_recording(cache_path, recording, source_context=source_context)
                compiled[role] = (problem, recording)
                append_capture_journal(
                    {
                        "event": "compiler_capture_attempt_succeeded",
                        "role": role,
                        "model_id": model_id,
                        "recording_content_hash": recording.get("recording_content_hash"),
                    },
                )
                break
            finally:
                close = getattr(inner, "aclose", None)
                if callable(close):
                    await close()
        else:
            raise UniversalityContractError(f"proof_compiler_attempts_exhausted:{role}")

    domain_recordings: dict[str, Any] = {}
    missing_domain_roles = [
        role
        for role in PLAIN_LANGUAGE_PROOF_REQUESTS
        if _read_local_recording(
            _local_recording_path(recording_root, role=role, kind="domain"),
            source_context=source_context,
        )
        is None
    ]
    if missing_domain_roles:
        event = (
            "cold_domain_closeout_resumed"
            if _capture_journal_has_event(
                recording_root,
                "cold_domain_closeout_started",
                source_context=source_context,
            )
            else "cold_domain_closeout_started"
        )
        append_capture_journal(
            {
                "event": event,
                "roles": missing_domain_roles,
                "artifact_write": "not_started",
            },
        )
    for role in PLAIN_LANGUAGE_PROOF_REQUESTS:
        problem, compiler_recording = compiled[role]
        cache_path = _local_recording_path(
            recording_root,
            role=role,
            kind="domain",
        )
        cached = _read_local_recording(cache_path, source_context=source_context)
        if cached is not None:
            if cached.get("role") != role:
                raise UniversalityContractError(f"domain_local_cache_identity_mismatch:{role}")
            if (
                explicit_model_plan
                and _mapping(cached.get("compiler_recording")) != compiled[role][1]
            ):
                raise UniversalityContractError(
                    f"domain_local_cache_compiler_identity_mismatch:{role}"
                )
            await _domain_run_from_recording(
                repo_root,
                role=role,
                recording=cached,
                source_context=source_context,
            )
            domain_recordings[role] = cached
            append_capture_journal(
                {
                    "event": "domain_local_recording_reused",
                    "role": role,
                    "recording_content_hash": cached.get("recording_content_hash"),
                },
            )
            continue
        recording = await _capture_domain_run(
            repo_root,
            role=role,
            compiler_recording=compiler_recording,
            problem=problem,
            source_context=source_context,
            workspace_root=recording_root,
        )
        await _domain_run_from_recording(
            repo_root,
            role=role,
            recording=recording,
            source_context=source_context,
        )
        _write_local_recording(cache_path, recording, source_context=source_context)
        domain_recordings[role] = recording
    if missing_domain_roles:
        append_capture_journal(
            {
                "event": "cold_domain_closeout_completed",
                "roles": missing_domain_roles,
                "artifact_write": "not_started",
            },
        )
    return domain_recordings


async def _domain_run_from_recording(
    repo_root: Path,
    *,
    role: str,
    recording: Mapping[str, Any],
    source_context: CandidateSubstrateSourceContext | None = None,
) -> dict[str, Any]:
    """Re-derive one semantic run trace from frozen owner-response evidence."""

    domain_run, _, _ = await _domain_run_and_normalized_recording(
        repo_root,
        role=role,
        recording=recording,
        source_context=source_context,
    )
    return domain_run


def _n10_replay_tempdir(
    *,
    prefix: str,
    retained_scratch_root: Path | None,
    source_context: CandidateSubstrateSourceContext | None = None,
    default_parent: Path | None = None,
) -> contextlib.AbstractContextManager[str]:
    """Retain replay scratch only after admitting its root to the caller workspace."""

    if retained_scratch_root is None:
        if source_context is not None:
            default_parent = source_context.require_workspace_tree(
                default_parent if default_parent is not None else source_context.workspace_root
            )
        return TemporaryDirectory(prefix=prefix, dir=default_parent)
    requested = Path(retained_scratch_root).expanduser()
    if not requested.is_absolute():
        raise ValueError("retained_scratch_root_must_be_absolute")
    try:
        retained_root = requested.resolve(strict=True)
    except OSError as exc:
        raise ValueError("retained_scratch_root_missing") from exc
    if not retained_root.is_dir():
        raise ValueError("retained_scratch_root_not_directory")
    if source_context is not None:
        retained_root = source_context.require_workspace_tree(retained_root)
    return TemporaryDirectory(prefix=prefix, dir=retained_root, delete=False)


async def _domain_run_and_normalized_recording(
    repo_root: Path,
    *,
    role: str,
    recording: Mapping[str, Any],
    historical_domain_run: Mapping[str, Any] | None = None,
    source_context: CandidateSubstrateSourceContext | None = None,
    retained_scratch_root: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any], tuple[GyComparisonAdmission, ...]]:
    """Re-derive current owners and supersede no-context fixed-vertical evidence."""

    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.http.services.control.generation_cycle import (
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.quality.generation_cycle import N4GenerationPort
    from polisyos.runtime.quality.recursive_generation_cycle import (
        RecursiveCycleBudget,
    )
    from polisyos.scientist.orchestration.engine.budget import (
        BudgetLimit,
        BudgetState,
    )
    from tools.quality.validation.check_layer3_gy_design_generation_contract import (
        RecordedGenerationReplayClient,
    )

    stable = {key: value for key, value in recording.items() if key != "recording_content_hash"}
    if recording.get("recording_content_hash") != _semantic_hash(stable):
        raise UniversalityContractError("domain_run_recording_content_hash_mismatch")
    if recording.get("role") != role:
        raise UniversalityContractError("domain_run_recording_role_mismatch")
    prior_context_receipt = _mapping(recording.get("historical_context_rebind_receipt"))
    prior_authority_receipt = _mapping(recording.get("authority_source_migration_receipt"))
    prior_admission = _mapping(recording.get("authority_source_admission"))
    recording_schema = recording.get("schema_version")
    if recording_schema == _DOMAIN_RUN_RECORDING_SCHEMA_VERSION:
        if not prior_admission:
            raise UniversalityContractError("authority_source_admission_missing")
        if (
            prior_admission.get("admission_kind") == "migrated" or prior_context_receipt
        ) and historical_domain_run is None:
            raise UniversalityContractError("domain_run_historical_route_projection_missing")
        prior_issues = _authority_source_admission_issues(
            recording,
            replayed_domain_run=_mapping(historical_domain_run),
            expected_role=role,
        )
        if prior_issues:
            raise UniversalityContractError(
                "authority_source_admission_invalid:" + ",".join(prior_issues)
            )
    elif recording_schema == _LEGACY_DOMAIN_RUN_RECORDING_SCHEMA_VERSION:
        if prior_admission or prior_authority_receipt:
            raise UniversalityContractError("authority_source_legacy_admission_shape_invalid")
        required_predecessor = _AUTHORITY_SOURCE_REQUIRED_PREDECESSOR_RECORDING_HASHES.get(role)
        if required_predecessor is None:
            raise UniversalityContractError("authority_source_legacy_predecessor_not_registered")
        if recording.get("recording_content_hash") != required_predecessor:
            raise UniversalityContractError("authority_source_predecessor_recording_mismatch")
        if not _controlled_authority_source_projection_issues(
            _compiled_authority_source_projection(recording.get("compiled_run"))
        ):
            raise UniversalityContractError("authority_source_legacy_recording_already_controlled")
    else:
        raise UniversalityContractError("authority_source_recording_schema_mismatch")
    if prior_context_receipt:
        prior_issues = _historical_context_rebind_receipt_issues(
            recording,
            replayed_domain_run=_mapping(historical_domain_run),
        )
        if prior_issues:
            raise UniversalityContractError(
                "authority_source_prior_context_receipt_invalid:" + ",".join(prior_issues)
            )
    compiler_recording = _mapping(recording.get("compiler_recording"))
    problem = await _replay_compiler_recording(compiler_recording)
    context = _cycle_context_for_problem(
        repo_root,
        problem=problem,
        source_context=source_context,
    )
    observed_context_hash = getattr(context, "content_hash", None)
    recorded_context_hash = recording.get("cycle_substrate_context_content_hash")
    context_rebind_required = observed_context_hash != recorded_context_hash
    context_rebind = (
        (str(recorded_context_hash or ""), str(observed_context_hash or ""))
        if context_rebind_required
        else None
    )
    if context_rebind_required and historical_domain_run is None:
        raise UniversalityContractError("domain_run_context_binding_drift")
    try:
        captured_compiled = CompiledRecursiveGenerationCycleRun.model_validate(
            recording.get("compiled_run")
        )
    except ValidationError as exc:
        if not _is_historical_recursive_hash_drift(exc):
            raise
        _verify_historical_compiled_envelope(
            recording=recording,
            problem=problem,
            observed_context_hash=recorded_context_hash,
        )
    else:
        if captured_compiled.design_problem != problem:
            raise UniversalityContractError("domain_run_compiler_problem_drift")
        if captured_compiled.cycle_substrate_context_ref != recorded_context_hash:
            raise UniversalityContractError("domain_run_compiled_context_drift")
        if captured_compiled.content_hash != recording.get("compiled_run_content_hash"):
            raise UniversalityContractError("domain_run_compiled_receipt_drift")
        if captured_compiled.design_problem_ref != recording.get("design_problem_ref"):
            raise UniversalityContractError("domain_run_design_problem_ref_drift")
    if (
        recording_schema == _LEGACY_DOMAIN_RUN_RECORDING_SCHEMA_VERSION
        and historical_domain_run is None
    ):
        raise UniversalityContractError("authority_source_migration_historical_route_missing")

    n4_recording = _mapping(recording.get("n4_recording"))
    organ_run: object | None = None
    if context is None:
        _verify_superseded_no_context_n4_recording(
            n4_recording,
            problem=problem,
        )
    else:
        organ_run = await _replay_n4_recording(
            repo_root,
            problem=problem,
            cycle_substrate_context=context,
            recording=n4_recording,
            context_rebind=context_rebind,
        )

    compiler_replay = _ReplayGateway(compiler_recording)
    span_replay = _ReplayGateway(
        {
            "schema_version": compiler_recording.get("schema_version"),
            "model_ids": [str(compiler_recording.get("span_model_id") or "")],
            "calls": _mappings(compiler_recording.get("span_calls")),
        }
    )
    n4_port = N4GenerationPort(
        model_id=str(n4_recording.get("model_id") or PROOF_MODEL_ID),
        llm_client=(
            RecordedGenerationReplayClient(dict(n4_recording)) if context is not None else None
        ),
        repo_root=repo_root,
        cycle_substrate_context=context,
    )
    sessions_by_node_ref: dict[str, ConfidenceLedgerSession] = {}
    with (
        _n10_replay_tempdir(
            prefix=f"gy-depth-n-{role}-n9-verification-",
            retained_scratch_root=retained_scratch_root,
            source_context=source_context,
            default_parent=(source_context.workspace_root if source_context is not None else None),
        ) as temp_dir,
        _temporary_environment(_mapping(n4_recording.get("effective_environment"))),
    ):
        state_root = Path(temp_dir)
        if source_context is not None:
            state_root = source_context.require_workspace_tree(state_root)
            source_context.require_workspace_path(state_root / "cas")
            source_context.require_workspace_path(state_root / "state")
        controller = _governed_verification_recursive_controller(
            repo_root,
            expected_problem=problem,
            model_id=PROOF_MODEL_ID,
            cycle_substrate_context=context,
            n4_generation_port=n4_port,
            state_root=state_root,
            sessions_by_node_ref=sessions_by_node_ref,
        )
        compiled = await _compile_and_run_verification_recursive_generation_cycle(
            repo_root,
            raw_request=str(compiler_recording.get("raw_request") or ""),
            context=_mapping(compiler_recording.get("context")),
            model_name=str(compiler_recording.get("model_id") or ""),
            compiler_gateway=compiler_replay,
            controller=controller,
            span_support_client=span_replay,
            budget_state=BudgetState(
                limits={"run": BudgetLimit(key="run", max_usd=Decimal("5.0"))}
            ),
            recursive_budget=RecursiveCycleBudget(
                max_depth=0,
                max_nodes=1,
                min_cycles_per_leaf=1,
                max_cycles_per_leaf=1,
            ),
            cycle_substrate_context=context,
        )
        comparison_proofs = _depth_compiled_receipt_comparison_proofs(
            compiled,
            sessions_by_node_ref=sessions_by_node_ref,
            repo_root=repo_root,
        )
    compiler_replay.assert_exhausted()
    span_replay.assert_exhausted()
    if compiled.design_problem != problem:
        raise UniversalityContractError("domain_run_live_compiler_problem_drift")
    if compiled.cycle_substrate_context_ref != observed_context_hash:
        raise UniversalityContractError("domain_run_live_context_drift")
    if compiled.design_problem_ref != recording.get("design_problem_ref"):
        raise UniversalityContractError("domain_run_live_design_problem_ref_drift")
    if context is None:
        _assert_no_context_cycle_binding(compiled)
        projection = _no_context_generation_projection(compiled)
        normalized_recording = _domain_run_recording(
            role=role,
            compiler_recording=compiler_recording,
            n4_recording=_no_context_generation_recording(problem),
            cycle_substrate_context=None,
            compiled=compiled,
            attach_controlled_admission=False,
        )
    else:
        if organ_run is None:  # pragma: no cover - guarded by the context branch.
            raise UniversalityContractError("proof_n4_replay_result_missing")
        _assert_n4_cycle_binding(compiled, organ_run)
        replayed_n4_projection = _n4_owner_projection(organ_run)
        projection = {
            **replayed_n4_projection,
            "generation_owner": (
                "polisyos.runtime.quality.design_generation."
                "generate_design_candidate_bundle_under_a"
            ),
            "generation_channel": "n4_owner",
        }
        normalized_n4_recording = _normalize_replayed_n4_recording(
            n4_recording,
            replayed_projection=replayed_n4_projection,
            context_rebind=context_rebind,
            repo_root=repo_root,
        )
        if context_rebind_required:
            normalized_recording = _domain_run_recording(
                role=role,
                compiler_recording=compiler_recording,
                n4_recording=normalized_n4_recording,
                cycle_substrate_context=context,
                compiled=compiled,
                attach_controlled_admission=False,
            )
        else:
            normalized_recording = _refresh_domain_run_recording(
                recording,
                n4_recording=normalized_n4_recording,
                cycle_substrate_context=context,
                compiled=compiled,
            )
    requires_authority_source_migration = False
    comparison_lineage_migrated = False
    replayed_authority_projection = _compiled_authority_source_projection(
        normalized_recording.get("compiled_run")
    )
    replayed_authority_issues = _controlled_authority_source_projection_issues(
        replayed_authority_projection
    )
    if replayed_authority_issues:
        raise UniversalityContractError(
            "authority_source_replayed_projection_invalid:" + ",".join(replayed_authority_issues)
        )
    live_recording_for_comparison = copy.deepcopy(normalized_recording)
    if prior_admission:
        expected_recording = _without_authority_source_migration_receipt(recording)
        live_recording_admission = _admit_controlled_recording_for_comparison(
            normalized_recording,
            role=role,
            receipt_proofs=comparison_proofs,
        )
        live_recording_plan = build_gy_comparison_projection_plan(
            normalized_recording,
            admissions=(live_recording_admission,),
        )
        normalized_recording = _reconcile_controlled_recording(
            expected_recording,
            normalized_recording,
            comparison_plan=live_recording_plan,
            role=role,
            admission_arm=str(prior_admission.get("admission_kind") or ""),
        )
        comparison_lineage_migrated = normalized_recording != expected_recording
    elif recording_schema == _LEGACY_DOMAIN_RUN_RECORDING_SCHEMA_VERSION:
        if context_rebind_required:
            raise UniversalityContractError("authority_source_migration_context_rebind_conflict")
        requires_authority_source_migration = True
    domain_run = _project_domain_run(
        repo_root,
        role=role,
        raw_request=str(compiler_recording.get("raw_request") or ""),
        compiler_recording=compiler_recording,
        compiled=compiled,
        generation_projection=projection,
        cycle_substrate_context=context,
        recording_content_hash=str(normalized_recording.get("recording_content_hash") or ""),
    )
    if prior_admission and comparison_lineage_migrated:
        normalized_recording, domain_run = (
            _reissue_authority_source_envelopes_after_comparison_migration(
                normalized_recording,
                prior_admission=prior_admission,
                prior_migration_receipt=prior_authority_receipt,
                replayed_domain_run=domain_run,
                expected_role=role,
            )
        )
    elif prior_admission:
        if prior_authority_receipt:
            normalized_recording["authority_source_migration_receipt"] = copy.deepcopy(
                prior_authority_receipt
            )
        normalized_recording["authority_source_admission"] = copy.deepcopy(prior_admission)
        normalized_recording["recording_content_hash"] = _semantic_hash(
            {
                key: value
                for key, value in normalized_recording.items()
                if key != "recording_content_hash"
            }
        )
        domain_run["recording_content_hash"] = normalized_recording["recording_content_hash"]
        domain_run["content_hash"] = _semantic_hash(
            {key: value for key, value in domain_run.items() if key != "content_hash"}
        )
    if requires_authority_source_migration:
        if historical_domain_run is None:
            raise UniversalityContractError("authority_source_migration_historical_route_missing")
        normalized_recording = _attach_authority_source_migration_receipt(
            historical_recording=recording,
            refreshed_recording=normalized_recording,
            historical_domain_run=historical_domain_run,
            replayed_domain_run=domain_run,
            expected_role=role,
        )
        domain_run = _project_domain_run(
            repo_root,
            role=role,
            raw_request=str(compiler_recording.get("raw_request") or ""),
            compiler_recording=compiler_recording,
            compiled=compiled,
            generation_projection=projection,
            cycle_substrate_context=context,
            recording_content_hash=str(normalized_recording.get("recording_content_hash") or ""),
        )
    expected_ref = gy_content_hash(problem.model_dump(mode="json"))
    if domain_run["compiler_receipt"]["design_problem_ref"] != expected_ref:
        raise UniversalityContractError("domain_run_compiler_receipt_drift")
    if context_rebind_required:
        if historical_domain_run is None:  # pragma: no cover - guarded above.
            raise UniversalityContractError("domain_run_context_binding_drift")
        receipt = _build_historical_context_rebind_receipt(
            recording,
            historical_domain_run=historical_domain_run,
            replayed_domain_run=domain_run,
            replayed_context_content_hash=str(observed_context_hash or ""),
            replayed_compiled_run_content_hash=str(compiled.content_hash),
            replayed_n4_recording_content_hash=str(
                normalized_n4_recording.get("recording_content_hash") or ""
            ),
        )
        normalized_recording["historical_context_rebind_receipt"] = receipt
        normalized_recording["recording_content_hash"] = _semantic_hash(
            {
                key: value
                for key, value in normalized_recording.items()
                if key != "recording_content_hash"
            }
        )
        domain_run = _project_domain_run(
            repo_root,
            role=role,
            raw_request=str(compiler_recording.get("raw_request") or ""),
            compiler_recording=compiler_recording,
            compiled=compiled,
            generation_projection=projection,
            cycle_substrate_context=context,
            recording_content_hash=str(normalized_recording.get("recording_content_hash") or ""),
        )
    if _mapping(normalized_recording.get("historical_context_rebind_receipt")):
        receipt_issues = _historical_context_rebind_receipt_issues(
            normalized_recording,
            replayed_domain_run=domain_run,
        )
        if receipt_issues:
            raise UniversalityContractError(
                "domain_run_context_rebind_receipt_invalid:" + ",".join(receipt_issues)
            )
    admission_issues = _authority_source_admission_issues(
        normalized_recording,
        replayed_domain_run=domain_run,
        expected_role=role,
    )
    if admission_issues:
        raise UniversalityContractError(
            "authority_source_admission_invalid:" + ",".join(admission_issues)
        )
    recording_admission = _admit_controlled_recording_for_comparison(
        live_recording_for_comparison,
        role=role,
        receipt_proofs=comparison_proofs,
        aligned_recording=normalized_recording,
    )
    return domain_run, normalized_recording, (recording_admission,)


def _is_historical_recursive_hash_drift(exc: ValidationError) -> bool:
    """Return whether current validation found only the known historical hash drift."""

    errors = exc.errors(
        include_url=False,
        include_context=False,
        include_input=False,
    )
    return errors == [
        {
            "type": "value_error",
            "loc": ("recursive_run",),
            "msg": "Value error, recursive_generation_cycle_content_hash_mismatch",
        }
    ]


def _verify_historical_compiled_envelope(
    *,
    recording: Mapping[str, Any],
    problem: object,
    observed_context_hash: object,
) -> None:
    """Verify a superseded compiled receipt before re-running current owners.

    The captured DTO is historical provenance only. Its recorded hashes and
    compiler/world bindings must still verify exactly; current authority comes
    solely from the live N6-N9 rederive that follows this boundary.
    """

    compiled_payload = _mapping(recording.get("compiled_run"))
    recursive_payload = _mapping(compiled_payload.get("recursive_run"))
    if not compiled_payload or not recursive_payload:
        raise UniversalityContractError("domain_run_historical_compiled_receipt_missing")

    recursive_stable = {
        key: value
        for key, value in recursive_payload.items()
        if key not in {"content_hash", "leaf_nodes"}
    }
    if recursive_payload.get("content_hash") != _semantic_hash(recursive_stable):
        raise UniversalityContractError("domain_run_historical_recursive_receipt_tampered")

    compiled_stable = {
        key: value for key, value in compiled_payload.items() if key != "content_hash"
    }
    compiled_recursive = _mapping(compiled_stable.get("recursive_run"))
    compiled_recursive.pop("leaf_nodes", None)
    compiled_stable["recursive_run"] = compiled_recursive
    compiled_hash = compiled_payload.get("content_hash")
    if compiled_hash != _semantic_hash(compiled_stable):
        raise UniversalityContractError("domain_run_historical_compiled_receipt_tampered")
    if compiled_hash != recording.get("compiled_run_content_hash"):
        raise UniversalityContractError("domain_run_compiled_receipt_drift")

    problem_payload = problem.model_dump(mode="json")
    expected_problem_ref = _semantic_hash(problem_payload)
    if compiled_payload.get("design_problem") != problem_payload:
        raise UniversalityContractError("domain_run_compiler_problem_drift")
    if (
        compiled_payload.get("design_problem_ref") != expected_problem_ref
        or recording.get("design_problem_ref") != expected_problem_ref
        or recursive_payload.get("root_design_problem_ref") != expected_problem_ref
    ):
        raise UniversalityContractError("domain_run_design_problem_ref_drift")
    if compiled_payload.get("cycle_substrate_context_ref") != observed_context_hash:
        raise UniversalityContractError("domain_run_compiled_context_drift")


def _project_domain_run(
    repo_root: Path,
    *,
    role: str,
    raw_request: str,
    compiler_recording: Mapping[str, Any],
    compiled: object,
    generation_projection: Mapping[str, Any],
    cycle_substrate_context: object | None,
    recording_content_hash: str,
) -> dict[str, Any]:
    """Project compiler and current cycle-owner evidence into one typed trace."""

    from polisyos.pdc import gy_content_hash

    recursive_run = compiled.recursive_run
    nodes = tuple(recursive_run.nodes)
    if len(nodes) != 1 or nodes[0].cycle_run is None:
        raise UniversalityContractError("domain_run_recursive_leaf_invalid")
    cycle_run = nodes[0].cycle_run
    if len(cycle_run.cycles) != 1:
        raise UniversalityContractError("domain_run_cycle_denominator_invalid")
    cycle = cycle_run.cycles[0]
    value = cycle.value_port
    selection_receipt = value.method_selection_receipt
    acquisition_report = cycle.acquisition_routing_report
    grounding_observation = cycle.grounding.model_dump(mode="json")
    value_observation = _domain_value_observation_projection(value)
    promotion_payload = cycle_run.promotion_port.model_dump(mode="json")
    promotion_receipts = _mappings(promotion_payload.get("receipts"))
    promotion_authority_provenance = sorted(
        {
            str(
                _mapping(receipt.get("confidence_ledger_projection")).get("authority_provenance")
                or "not_established"
            )
            for receipt in promotion_receipts
        }
    )
    dispositions = _mappings(generation_projection.get("grounding_dispositions"))
    selected_disposition = next(
        (
            row
            for row in dispositions
            if str(row.get("candidate_id") or row.get("proposal_id") or "")
            == cycle.selected_candidate_ref
        ),
        None,
    )
    proposed = _mappings(generation_projection.get("proposed_interventions"))
    evidence_witness = _domain_evidence_witness(
        selected_candidate_ref=cycle.selected_candidate_ref,
        design_problem_ref=compiled.design_problem_ref,
        grounding=cycle.grounding,
        value=value,
        terminal=recursive_run.terminal,
        planner_report=acquisition_report,
    )
    evidence_kind = str(evidence_witness["kind"])
    decision_grade = str(evidence_witness["decision_grade"])
    promotion_summary = _with_depth_promotion_summary_identity(
        {
            "attempted": True,
            "owner": "polisyos.runtime.quality.promotion_sequence.CanonicalN9PromotionPort",
            "authority_scope": recursive_run.authority_scope,
            "authority_provenance": promotion_authority_provenance,
            "status": promotion_payload.get("status"),
            "reason": promotion_payload.get("reason"),
            "receipt_count": len(promotion_receipts),
            "all_receipts_non_consumer": bool(promotion_receipts)
            and all(receipt.get("consumer_promotable") is False for receipt in promotion_receipts),
            "certified_candidate_ids": _strings(promotion_payload.get("certified_candidate_ids")),
        },
        projection_scope="depth_n_stage_verification_promotion_summary",
    )
    stage_trace: dict[str, Any] = {
        "generation": {
            "attempted": True,
            "owner": str(
                generation_projection.get("generation_owner")
                or "polisyos.runtime.quality.design_generation."
                "generate_design_candidate_bundle_under_a"
            ),
            "status": generation_projection.get("status"),
            "generation_channel": str(
                generation_projection.get("generation_channel") or "n4_owner"
            ),
            "prompt_slice_content_hash": generation_projection.get(
                "lever_space_prompt_slice_content_hash"
            ),
            "prompt_slice_operator_kinds": _strings(
                generation_projection.get("prompt_slice_operator_kinds")
            ),
            "proposed_lever_ids": [str(row.get("operator_kind") or "") for row in proposed],
            "proposed_candidate_ids": [str(row.get("proposal_id") or "") for row in proposed],
            "proposed_raw_candidate_hashes": [
                str(row.get("raw_candidate_hash") or "") for row in proposed
            ],
        },
        "grounding": {
            "attempted": True,
            "owner": "polisyos.runtime.quality.generation_cycle.PolicyGroundingPort",
            "status": cycle.grounding.status,
            "source": cycle.grounding.grounding_source,
            "selected_candidate_ref": cycle.selected_candidate_ref,
            "selected_disposition": (
                str(selected_disposition.get("disposition") or "")
                if selected_disposition is not None
                else cycle.grounding.grounding_disposition
            ),
            "dispositions": [
                {
                    "candidate_id": row.get("candidate_id"),
                    "proposal_id": row.get("proposal_id"),
                    "disposition": row.get("disposition"),
                    "raw_candidate_hash": row.get("raw_candidate_hash"),
                }
                for row in dispositions
            ],
            "issue_codes": list(cycle.grounding.issue_codes),
            "owner_observation": grounding_observation,
            "owner_observation_content_hash": gy_content_hash(grounding_observation),
        },
        "simulation": {
            "attempted": True,
            "owner": "polisyos.runtime.quality.generation_cycle.JointSimulationPort",
            "status": cycle.simulation.status,
            "authority_blockers": list(cycle.simulation.authority_blockers),
            "world_model_record_content_hash": (
                cycle.simulation.world_model_record.content_hash
                if cycle.simulation.world_model_record is not None
                else None
            ),
            "k_world_ref_before": cycle.simulation.k_world_ref_before,
            "k_world_ref_after": cycle.simulation.k_world_ref_after,
        },
        "value": {
            "attempted": True,
            "owner": "polisyos.runtime.quality.generation_cycle.FoundryValuePort",
            "status": value.status,
            "authority_blockers": list(value.authority_blockers),
            "decision_grade": value.decision_grade,
            "selected_method_fqn": value.selected_method_fqn,
            "advisor_selection_receipt_content_hash": (
                selection_receipt.content_hash if selection_receipt is not None else None
            ),
            "acquisition_requirement_id": (
                value.acquisition_requirement.requirement_gap_id
                if value.acquisition_requirement is not None
                else None
            ),
            "owner_observation": value_observation,
            "owner_observation_content_hash": gy_content_hash(value_observation),
        },
        "acquisition": {
            "attempted": acquisition_report is not None,
            "owner": "polisyos.runtime.quality.acquisition_planner",
            "route_kind": ("n7_requirement_gap" if acquisition_report is not None else None),
            "planner_report_content_hash": (
                gy_content_hash(
                    acquisition_report.model_dump(mode="json", exclude={"generated_at"})
                )
                if acquisition_report is not None
                else None
            ),
        },
        "promotion": promotion_summary,
    }
    compiler_receipt = {
        "owner": (
            "polisyos.runtime.http.services.control.nl_pipeline."
            "build_design_problem_from_nl_request"
        ),
        "tool_name": "emit_design_problem",
        "model_id": compiler_recording.get("model_id"),
        "raw_request_content_hash": compiler_recording.get("raw_request_content_hash"),
        "recording_content_hash": compiler_recording.get("recording_content_hash"),
        "design_problem_ref": compiled.design_problem_ref,
        "used_committed_fixture": False,
    }
    run: dict[str, Any] = {
        "schema_version": "policyos.layer3.gy.n10.domain_run.v1",
        "domain_role": role,
        "raw_request": raw_request,
        "compiler_receipt": compiler_receipt,
        "design_problem": compiled.design_problem.model_dump(mode="json"),
        "design_problem_ref": compiled.design_problem_ref,
        "cycle_substrate_context_ref": getattr(cycle_substrate_context, "content_hash", None),
        "recursive_run_content_hash": recursive_run.content_hash,
        "generation_cycle_run_id": cycle_run.run_id,
        "stage_trace": stage_trace,
        "terminal": recursive_run.terminal.model_dump(mode="json"),
        "terminal_distribution": {
            "terminal_kind": recursive_run.terminal.kind.value,
            "evidence_kind": evidence_kind,
            "decision_grade": decision_grade,
            "count": 1,
        },
        "evidence_witness": evidence_witness,
        "promotion_reached": bool(cycle_run.promotion_port.certified_candidate_ids),
        "recording_content_hash": recording_content_hash,
    }
    if role == "education":
        baseline = _read_json(repo_root / N10A_TRACE_PATH)
        baseline_diff = _mapping(baseline.get("baseline_diff"))
        baseline_terminal = str(baseline_diff.get("baseline_terminal_kind") or "")
        run["baseline_diff"] = {
            "baseline_terminal": baseline_terminal,
            "current_terminal": recursive_run.terminal.kind.value,
            "moved_past_a_spec_gap": (
                baseline_terminal == "a_spec_gap"
                and recursive_run.terminal.kind.value != "a_spec_gap"
            ),
            "unlocked_stages": [
                name
                for name, stage in stage_trace.items()
                if isinstance(stage, Mapping) and stage.get("attempted") is True
            ],
        }
    run["content_hash"] = _semantic_hash(run)
    return run


def _canonical_acquisition_route_witness(
    *,
    selected_candidate_ref: str,
    design_problem_ref: str,
    expected_gap_source: str,
    gap: object,
    terminal: object,
    planner_report: object | None,
) -> dict[str, Any]:
    """Resolve and recompute one exact owner gap-to-planner route."""

    from polisyos.pdc import SearchTerminalKind, gy_content_hash
    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionPlannerReport,
        AcquisitionRequirementGap,
        plan_requirement_gap_acquisition,
    )

    requirement_gap = AcquisitionRequirementGap.model_validate(gap)
    binding = requirement_gap.metadata.get("candidate_binding")
    report = AcquisitionPlannerReport.model_validate(planner_report)
    expected_report = plan_requirement_gap_acquisition(
        run_id=report.run_id,
        requirement_gaps=(requirement_gap,),
        generated_at=report.generated_at,
    )
    terminal_kind = getattr(getattr(terminal, "kind", None), "value", None)
    terminal_data_need = getattr(terminal, "data_need_spec", None)
    terminal_costed_plan = getattr(terminal, "costed_plan", None)
    if (
        terminal_kind != SearchTerminalKind.ACQUISITION_REQUIRED.value
        or requirement_gap.metadata.get("source") != expected_gap_source
        or not isinstance(binding, Mapping)
        or binding.get("candidate_id") != selected_candidate_ref
        or binding.get("design_problem_ref") != design_problem_ref
        or terminal_data_need != requirement_gap.model_dump(mode="json")
        or not isinstance(terminal_costed_plan, Mapping)
        or terminal_costed_plan.get("canonical_planner_report") != report.model_dump(mode="json")
        or report != expected_report
    ):
        raise UniversalityContractError("domain_acquisition_route_owner_binding_invalid")
    gap_payload = requirement_gap.model_dump(mode="json")
    report_payload = report.model_dump(mode="json")
    return {
        "owner_schema": requirement_gap.schema_version,
        "owner_content_hash": gy_content_hash(gap_payload),
        "planner_report_content_hash": gy_content_hash(report_payload),
        "requirement_gap_id": requirement_gap.requirement_gap_id,
    }


def _domain_value_observation_projection(
    observation: ValuePortObservation, *, recorded: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Project typed N8 evidence onto its observed historical or current wire shape."""

    interaction_fields = {
        "n5_interaction_schema_version",
        "numeric_interaction",
        "numeric_interaction_basis",
        "interaction_sampling_status",
    }
    if recorded is None or interaction_fields.issubset(recorded):
        return observation.model_dump(mode="json", exclude={"wall_time_ms"})
    if not interaction_fields.isdisjoint(recorded):
        raise UniversalityContractError("domain_value_observation_interaction_fields_incomplete")
    # The frozen pre-interaction owner projection omitted only this nullable group.
    historical = observation.model_dump(mode="json", exclude={"wall_time_ms", *interaction_fields})
    if historical.keys() != recorded.keys() - {"wall_time_ms"}:
        raise UniversalityContractError("domain_value_observation_legacy_shape_invalid")
    return historical


def _domain_evidence_witness(
    *,
    selected_candidate_ref: str,
    design_problem_ref: str,
    grounding: object,
    value: object,
    terminal: object,
    planner_report: object | None,
) -> dict[str, Any]:
    """Derive one degradation class only from validated owner observations."""

    from polisyos.foundry.methods.selection.advisor import (
        reachable_value_method_fqns,
    )
    from polisyos.pdc import SearchTerminalKind, gy_content_hash
    from polisyos.runtime.quality.acquisition_planner import AcquisitionRequirementGap
    from polisyos.runtime.quality.generation_cycle import (
        CandidateGroundingObservation,
        ValuePortObservation,
    )

    grounding_observation = CandidateGroundingObservation.model_validate(grounding)
    value_observation = ValuePortObservation.model_validate(value)
    terminal_kind = getattr(getattr(terminal, "kind", None), "value", None)
    if terminal_kind != SearchTerminalKind.ACQUISITION_REQUIRED.value:
        raise UniversalityContractError("domain_evidence_terminal_not_acquisition")
    if value_observation.candidate_id != selected_candidate_ref:
        raise UniversalityContractError("domain_value_owner_candidate_binding_invalid")
    if not design_problem_ref:
        raise UniversalityContractError("domain_design_problem_binding_missing")
    blocking_obligations = tuple(getattr(terminal, "blocking_obligations", ()) or ())
    grounding_payload = grounding_observation.model_dump(mode="json")
    value_payload = _domain_value_observation_projection(
        value_observation, recorded=value if isinstance(value, Mapping) else None
    )
    common = {
        "schema_version": "policyos.layer3.gy.n10.degradation_witness.v1",
        "decision_grade": "blocked",
        "candidate_ref": selected_candidate_ref,
        "design_problem_ref": design_problem_ref,
        "grounding_owner_content_hash": gy_content_hash(grounding_payload),
        "value_owner_content_hash": gy_content_hash(value_payload),
    }

    if value_observation.authority_blockers == ("method_estimand_binding_mismatch",):
        receipt = value_observation.method_selection_receipt
        grounding_gap = grounding_observation.acquisition_requirement
        if (
            value_observation.status != "value_blocked"
            or value_observation.decision_grade != "blocked"
            or value_observation.acquisition_requirement is not None
            or receipt is None
            or receipt.selection_authority != "foundry_registry_advisor"
            or receipt.selected_method_fqn != value_observation.selected_method_fqn
            or receipt.denominator != reachable_value_method_fqns()
            or not value_observation.value_data_profile_content_hash
            or grounding_gap is None
            or "method_estimand_binding_mismatch" not in blocking_obligations
        ):
            raise UniversalityContractError("domain_estimand_refusal_owner_binding_invalid")
        route = _canonical_acquisition_route_witness(
            selected_candidate_ref=selected_candidate_ref,
            design_problem_ref=design_problem_ref,
            expected_gap_source="cgf_grounding_coverage",
            gap=grounding_gap,
            terminal=terminal,
            planner_report=planner_report,
        )
        payload: dict[str, Any] = {
            **common,
            "kind": "estimand_binding_refusal",
            "advisor_owner_schema": receipt.schema_version,
            "advisor_owner_content_hash": receipt.content_hash,
            "selection_context_hash": receipt.selection_context_hash,
            "selected_method_fqn": receipt.selected_method_fqn,
            "value_data_profile_content_hash": (value_observation.value_data_profile_content_hash),
            "grounding_route": route,
        }
    elif value_observation.authority_blockers == ("acquire_data:value_panel_data_missing",):
        gap = value_observation.acquisition_requirement
        if gap is None:
            raise UniversalityContractError("domain_l1_gap_owner_missing")
        gap = AcquisitionRequirementGap.model_validate(gap)
        binding = gap.metadata.get("candidate_binding")
        if (
            value_observation.status != "value_blocked"
            or value_observation.decision_grade != "blocked"
            or gap.metadata.get("source") != "l1_dcat_variable_availability"
            or not isinstance(binding, Mapping)
            or binding.get("candidate_id") != selected_candidate_ref
            or binding.get("design_problem_ref") != design_problem_ref
            or "acquire_data:value_panel_data_missing" not in blocking_obligations
        ):
            raise UniversalityContractError("domain_l1_gap_owner_binding_invalid")
        route = _canonical_acquisition_route_witness(
            selected_candidate_ref=selected_candidate_ref,
            design_problem_ref=design_problem_ref,
            expected_gap_source="l1_dcat_variable_availability",
            gap=gap,
            terminal=terminal,
            planner_report=planner_report,
        )
        payload = {
            **common,
            "kind": "owner_data_gap",
            "acquisition_route": route,
        }
    else:
        gap = grounding_observation.acquisition_requirement
        if (
            gap is None
            or value_observation.status != "value_blocked"
            or value_observation.decision_grade != "blocked"
        ):
            raise UniversalityContractError("domain_grounding_route_owner_missing")
        gap = AcquisitionRequirementGap.model_validate(gap)
        route = _canonical_acquisition_route_witness(
            selected_candidate_ref=selected_candidate_ref,
            design_problem_ref=design_problem_ref,
            expected_gap_source="cgf_grounding_coverage",
            gap=gap,
            terminal=terminal,
            planner_report=planner_report,
        )
        payload = {
            **common,
            "kind": "owner_acquisition_route",
            "acquisition_route": route,
        }
    payload["content_hash"] = gy_content_hash(payload)
    return payload


async def _complete_payload_from_recordings(
    repo_root: Path,
    *,
    recordings: Mapping[str, Any],
    historical_domain_runs: Mapping[str, Any] | None = None,
    source_context: CandidateSubstrateSourceContext | None = None,
    retained_scratch_root: Path | None = None,
) -> tuple[dict[str, Any], GyComparisonProjectionPlan]:
    """Aggregate three cached owner runs over the stable Task-12 evidence graph."""

    if set(recordings) != set(PLAIN_LANGUAGE_PROOF_REQUESTS):
        raise UniversalityContractError("proof_recording_domain_denominator_missing")
    base = _build_pending_payload(
        repo_root,
        lane="cached",
        source_context=source_context,
    )
    domain_runs: dict[str, Any] = {}
    normalized_recordings: dict[str, Any] = {}
    recording_admissions: list[GyComparisonAdmission] = []
    receipt_counts_by_role: dict[str, int] = {}
    for role in PLAIN_LANGUAGE_PROOF_REQUESTS:
        domain_run_kwargs: dict[str, Any] = {}
        if retained_scratch_root is not None:
            domain_run_kwargs["retained_scratch_root"] = retained_scratch_root
        (
            domain_run,
            normalized_recording,
            role_admissions,
        ) = await _domain_run_and_normalized_recording(
            repo_root,
            role=role,
            recording=_mapping(recordings.get(role)),
            historical_domain_run=(
                _mapping(historical_domain_runs.get(role))
                if historical_domain_runs is not None
                else None
            ),
            source_context=source_context,
            **domain_run_kwargs,
        )
        domain_runs[role] = domain_run
        normalized_recordings[role] = normalized_recording
        if len(role_admissions) != 1:
            raise UniversalityContractError(
                "controlled_recording_comparison_admission_denominator_invalid"
            )
        recording_admissions.extend(role_admissions)
        receipt_counts_by_role[role] = len(
            _controlled_recording_receipt_blocks(
                normalized_recording,
                role=role,
            )
        )
    base.update(
        {
            "proof_status": "complete",
            "capability_reality": {
                "producer": "implemented",
                "artifact": "implemented",
                "semantic_test": "implemented",
            },
            "proof_recordings": normalized_recordings,
            "domain_runs": domain_runs,
            "terminal_distributions": {
                role: copy.deepcopy(run["terminal_distribution"])
                for role, run in domain_runs.items()
            },
            "runtime_metrics": {"lane": "cached"},
        }
    )
    summary_admissions = _depth_summary_comparison_admissions(
        base,
        receipt_counts_by_role=receipt_counts_by_role,
    )
    plan = build_gy_comparison_projection_plan(
        base,
        admissions=tuple(recording_admissions) + summary_admissions,
    )
    _set_artifact_identities(base, plan)
    return base, plan


def declared_outputs() -> list[str]:
    """Return the canonical artifact path reserved for the Task-13 proof."""

    return [OUTPUT_PATH]


def check_provenance_stability(
    repo_root: Path,
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> dict[str, Any]:
    """Validate and cross-bind every frozen owner on the Stage-4 entry graph.

    Args:
        repo_root: Policy Engine checkout root.

    Returns:
        A content-only stability report. ``status=stable`` means every owner
        validator passed and every cross-artifact identity resolved.
    """

    root = repo_root.resolve()
    if source_context is not None:
        source_context.require_source_owner_root(root)
    dirty_paths = _dirty_upstream_paths(root)
    if dirty_paths:
        return {
            "status": "drifted",
            "issues": [{"code": "upstream_artifact_dirty", "paths": dirty_paths}],
        }
    if source_context is None:
        return copy.deepcopy(_cached_provenance_stability(root.as_posix()))
    return copy.deepcopy(
        _derive_provenance_stability(root.as_posix(), source_context=source_context)
    )


@functools.lru_cache(maxsize=2)
def _cached_provenance_stability(repo_root: str) -> dict[str, Any]:
    return _derive_provenance_stability(repo_root)


@contextlib.contextmanager
def _suppress_non_contract_process_output() -> Iterator[None]:
    """Contain diagnostics, including sinks bound to process file descriptors."""

    sys.stdout.flush()
    sys.stderr.flush()
    stdout_fd = os.dup(1)
    stderr_fd = os.dup(2)
    try:
        with open(os.devnull, "w", encoding="utf-8") as sink:  # noqa: PTH123
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                yield
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os.dup2(stdout_fd, 1)
        os.dup2(stderr_fd, 2)
        os.close(stdout_fd)
        os.close(stderr_fd)


def _derive_provenance_stability(
    repo_root: str,
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> dict[str, Any]:
    root = Path(repo_root)
    issues: list[dict[str, Any]] = []

    # Owner imports happen only after the module-level universality preflight.
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.design_problem import DesignProblem
    from tools.quality.validation import (
        check_layer3_gy_composition_artifacts as composition_validator,
    )
    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_validator,
    )
    from tools.quality.validation import (
        check_layer3_gy_n10_cg1_l2_relation_census as census_validator,
    )
    from tools.quality.validation import (
        check_layer3_gy_second_domain_pack as n10a_validator,
    )
    from tools.quality.validation import (
        check_layer3_gy_value_gate_contract as n8_validator,
    )

    n4 = _read_json(root / N4_PATH)
    census = _read_json(root / FORK_B_PATH)
    n8 = _read_json(root / N8_PATH)
    composition = _read_json(root / COMPOSITION_PATH)
    n10a_bundle = n10a_validator._load_frozen_bundle(root)

    with contextlib.chdir(root):
        n4_report = n4_validator.validate(root)
    _extend_owner_issues(issues, "n4", n4_report.get("issues"))
    try:
        census_validator._validate(census)
    except (KeyError, TypeError, ValueError) as exc:
        issues.append({"code": "fork_b_census_invalid", "error": str(exc)})
    _extend_owner_issues(issues, "n8", n8_validator.validate_payload(n8))
    _extend_owner_issues(
        issues,
        "n10a",
        n10a_validator.validate_bundle_payloads(
            n10a_bundle,
            root,
            source_context=source_context,
        ),
    )
    composition_report = composition_validator.validate(root)
    _extend_owner_issues(
        issues,
        "composition",
        composition_report.get("issues"),
    )

    n4_file_sha = _file_sha256(root / N4_PATH)
    census_input = _mapping(census.get("input_refs"))
    census_n4_sha = str(census_input.get("design_generation_artifact_sha256") or "")
    production = _mapping(n8.get("production_refusal"))
    if census_n4_sha != n4_file_sha:
        issues.append({"code": "n4_to_fork_b_artifact_binding_drift"})
    if str(production.get("n4_artifact_sha256") or "") != n4_file_sha:
        issues.append({"code": "n4_to_n8_artifact_binding_drift"})

    census_ref = {
        "artifact_ref": FORK_B_PATH,
        "content_hash": census.get("content_hash"),
        "raw_full_table_content_hash": census.get("raw_full_table_content_hash"),
        "n4_artifact_sha256": census_n4_sha,
    }
    n8_fork_b_ref = _mapping(n8.get("fork_b_census_receipt"))
    if census_ref["content_hash"] != n8_fork_b_ref.get("content_hash"):
        issues.append({"code": "fork_b_to_n8_content_binding_drift"})
    if census_ref["raw_full_table_content_hash"] != n8_fork_b_ref.get(
        "raw_full_table_content_hash"
    ):
        issues.append({"code": "fork_b_to_n8_raw_binding_drift"})

    n4_problem_refs = sorted(
        {
            str(item.get("design_problem_ref"))
            for item in _mappings(n4.get("generation_results"))
            if item.get("design_problem_ref")
        }
    )
    n8_problem_ref = str(production.get("design_problem_ref") or "")
    if n8_problem_ref not in n4_problem_refs:
        issues.append({"code": "n8_design_problem_not_in_n4_denominator"})

    frozen_comparator = _mapping(
        _mapping(n10a_bundle.get("census")).get("first_vertical_comparator")
    )
    live_comparator = n10a_validator._first_vertical_comparator(root)
    if frozen_comparator != live_comparator:
        issues.append({"code": "n10a_first_vertical_comparator_drift"})
    semantic_projection_hash = str(
        _mapping(live_comparator.get("source_hashes")).get(N8_PATH) or ""
    )
    n10a_comparator_hash = str(_mapping(frozen_comparator.get("source_hashes")).get(N8_PATH) or "")
    if semantic_projection_hash != n10a_comparator_hash:
        issues.append({"code": "n8_to_n10a_semantic_projection_drift"})

    smoke = _mapping(n10a_bundle.get("smoke_problem"))
    problem = DesignProblem.model_validate(smoke.get("design_problem"))
    canonical_problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    trace = _mapping(n10a_bundle.get("cycle_trace"))
    capture = _mapping(trace.get("n4_owner_capture"))
    capture_input = _mapping(capture.get("input_binding"))
    projection = _mapping(capture.get("owner_result_projection"))
    cycle_run = _mapping(trace.get("generation_cycle_run"))
    design_problem_refs = {
        "canonical": canonical_problem_ref,
        "capture_input": str(capture_input.get("design_problem_ref") or ""),
        "owner_projection": str(projection.get("design_problem_ref") or ""),
        "generation_cycle_run": str(cycle_run.get("design_problem_ref") or ""),
    }
    for index, cycle in enumerate(_mappings(cycle_run.get("cycles"))):
        design_problem_refs[f"cycle_{index}"] = str(cycle.get("design_problem_ref") or "")
    if len(set(design_problem_refs.values())) != 1:
        issues.append({"code": "education_design_problem_binding_drift"})

    prompt_hashes = {
        "owner_projection": _strings(projection.get("exact_call_prompt_hashes")),
        "responses": [
            str(item.get("prompt_hash") or "") for item in _mappings(capture.get("responses"))
        ],
        "journal": [
            str(item.get("prompt_hash") or "")
            for item in _mappings(
                _mapping(capture.get("journal_receipt")).get("call_evidence_rows")
            )
        ],
    }
    prompt_binding_mode = "exact_live_capture"
    prompt_binding_issues: list[str] = []
    if not prompt_hashes["owner_projection"]:
        prompt_binding_issues.append("owner_projection_prompt_hashes_missing")
    elif prompt_hashes["owner_projection"] != prompt_hashes["responses"]:
        prompt_binding_issues.append("owner_projection_response_prompt_drift")
    elif prompt_hashes["owner_projection"] != prompt_hashes["journal"]:
        replay_issues = n10a_validator._historical_n4_replay_receipt_issues(
            capture,
            problem=problem,
        )
        rebindings = _mappings(
            _mapping(capture.get("historical_replay_receipt")).get("call_rebindings")
        )
        historical_hashes = [str(item.get("historical_prompt_hash") or "") for item in rebindings]
        replay_hashes = [str(item.get("replay_prompt_hash") or "") for item in rebindings]
        if replay_issues:
            prompt_binding_issues.extend(replay_issues)
        if historical_hashes != prompt_hashes["journal"]:
            prompt_binding_issues.append("historical_journal_prompt_drift")
        if replay_hashes != prompt_hashes["owner_projection"]:
            prompt_binding_issues.append("historical_replay_prompt_drift")
        if not prompt_binding_issues:
            prompt_binding_mode = "verified_historical_replay"
    prompt_hashes["binding_mode"] = prompt_binding_mode
    if prompt_binding_issues:
        issues.append({"code": "education_prompt_hash_binding_drift"})

    n10a_census_hash = str(_mapping(n10a_bundle.get("census")).get("census_content_hash") or "")
    observed_composition_census_hashes = sorted(
        set(_values_for_key(composition, "census_content_hash"))
    )
    composition_status = (
        "bound"
        if composition_report.get("status") == "pass"
        and observed_composition_census_hashes == [n10a_census_hash]
        else "drifted"
    )
    if composition_status != "bound":
        issues.append({"code": "composition_to_n10a_census_binding_drift"})

    return {
        "status": "stable" if not issues else "drifted",
        "issues": issues,
        "source_refs": {
            "n4_artifact": N4_PATH,
            "n4_artifact_sha256": n4_file_sha,
            "fork_b_census": FORK_B_PATH,
            "n8_contract": N8_PATH,
            "n10a_census": N10A_CENSUS_PATH,
            "n10a_smoke_problem": N10A_SMOKE_PATH,
            "n10a_cycle_trace": N10A_TRACE_PATH,
            "composition_contract": COMPOSITION_PATH,
        },
        "census_ref": census_ref,
        "n8_fork_b_ref": {
            "content_hash": n8_fork_b_ref.get("content_hash"),
            "raw_full_table_content_hash": n8_fork_b_ref.get("raw_full_table_content_hash"),
            "usable_certified_relations": n8_fork_b_ref.get("usable_certified_relations"),
        },
        "first_vertical_refs": {
            "n8_design_problem_ref": n8_problem_ref,
            "n4_generation_design_problem_refs": n4_problem_refs,
            "semantic_projection_hash": semantic_projection_hash,
            "n10a_comparator_hash": n10a_comparator_hash,
        },
        "design_problem_refs": design_problem_refs,
        "prompt_hashes": prompt_hashes,
        "composition_ref": {
            "status": composition_status,
            "n10a_census_content_hash": n10a_census_hash,
            "observed_census_content_hashes": observed_composition_census_hashes,
        },
    }


def build_live_payload(
    repo_root: Path,
    *,
    lane: str = "lane0",
    source_context: CandidateSubstrateSourceContext | None = None,
    source_artifact_path: Path | None = None,
    retained_scratch_root: Path | None = None,
) -> dict[str, Any]:
    """Build either the cheap pending view or the cached completed proof.

    Args:
        repo_root: Policy Engine checkout root.
        lane: ``lane0`` returns the pre-proof owner graph; ``cached`` replays the
            committed live response recordings through the canonical owners.

    Returns:
        A content-bound pending or completed payload.

    Raises:
        UniversalityContractError: If the entry graph or recordings drift.
    """

    if retained_scratch_root is None:
        payload, _ = _build_live_payload_with_plan(
            repo_root,
            lane=lane,
            source_context=source_context,
            source_artifact_path=source_artifact_path,
        )
    else:
        payload, _ = _build_live_payload_with_plan(
            repo_root,
            lane=lane,
            source_context=source_context,
            source_artifact_path=source_artifact_path,
            retained_scratch_root=retained_scratch_root,
        )
    return payload


def _build_live_payload_with_plan(
    repo_root: Path,
    *,
    lane: str,
    source_context: CandidateSubstrateSourceContext | None = None,
    source_artifact_path: Path | None = None,
    retained_scratch_root: Path | None = None,
) -> tuple[dict[str, Any], GyComparisonProjectionPlan]:
    """Build a payload together with its ephemeral producer-bound plan."""

    root = repo_root.resolve()
    if lane == "lane0":
        payload = _build_pending_payload(root, lane=lane, source_context=source_context)
        return payload, GyComparisonProjectionPlan(entries=())
    if lane != "cached":
        raise UniversalityContractError(f"proof_lane_unknown:{lane}")
    path = source_artifact_path or (root / OUTPUT_PATH)
    if source_artifact_path is not None and source_context is not None:
        path = _require_candidate_output_path(root, path, source_context)
    else:
        path = path.expanduser().resolve()
    if not path.is_file():
        raise UniversalityContractError("proof_recordings_missing")
    committed = _read_json(path)
    recordings = _mapping(committed.get("proof_recordings"))
    replay_kwargs: dict[str, Any] = {
        "recordings": recordings,
        "historical_domain_runs": _mapping(committed.get("domain_runs")),
        "source_context": source_context,
    }
    if retained_scratch_root is not None:
        replay_kwargs["retained_scratch_root"] = retained_scratch_root
    return asyncio.run(_complete_payload_from_recordings(root, **replay_kwargs))


def _build_pending_payload(
    repo_root: Path,
    *,
    lane: str,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> dict[str, Any]:
    """Aggregate the stable pre-proof owner graph without claiming domain runs."""

    root = repo_root.resolve()
    stability = check_provenance_stability(root, source_context=source_context)
    if stability.get("status") != "stable":
        raise UniversalityContractError("provenance_stability_failed")

    n8 = _read_json(root / N8_PATH)
    census = _read_json(root / FORK_B_PATH)
    composition = _read_json(root / COMPOSITION_PATH)
    denominators = _mapping(n8.get("denominators"))
    families = _strings(denominators.get("native_contract_families"))
    education = _mapping(n8.get("education_refusal"))
    production = _mapping(n8.get("production_refusal"))

    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "rule_version": RULE_VERSION,
        "producer": PRODUCER,
        "proof_status": "proof_runs_pending",
        "universality_terminal_expectation": copy.deepcopy(UNIVERSALITY_TERMINAL_EXPECTATION),
        "capability_reality": {
            "producer": "producer_missing",
            "artifact": "artifact_missing",
            "semantic_test": "semantic_test_missing",
        },
        "content_hash_excluded_fields": list(GY_CONTENT_HASH_EXCLUDED_FIELDS),
        "source_refs": stability["source_refs"],
        "provenance_stability": stability,
        "domain_runs": {},
        "non_panel_evidence": {
            "fork": str(census.get("fork") or ""),
            "status": "acquisition_required",
            "native_contract_families": families,
            "supported_native_families": len(families),
            "fork_a_candidate_count": len(census.get("fork_a_evidence_candidate_refs") or []),
            "census_content_hash": census.get("content_hash"),
            "raw_census_content_hash": census.get("raw_full_table_content_hash"),
            "first_vertical_terminal": {
                "status": production.get("status"),
                "authority_blockers": list(production.get("authority_blockers") or []),
                "decision_grade": production.get("decision_grade"),
                "acquisition_requirement": production.get("acquisition_requirement"),
                "receipt_content_hash": production.get("content_hash"),
            },
        },
        "education_refusal": {
            "status": education.get("status"),
            "authority_blockers": list(education.get("authority_blockers") or []),
            "decision_grade": education.get("decision_grade"),
            "selected_method_fqn": education.get("selected_method_fqn"),
            "selection_receipt_content_hash": _mapping(
                education.get("method_selection_receipt")
            ).get("content_hash"),
            "receipt_content_hash": education.get("content_hash"),
        },
        "depth_evidence": _composition_depth_evidence(composition),
        "gy_g_strangle_receipt": copy.deepcopy(
            _mapping(composition.get("depth_n_strangle_receipt"))
        ),
        "pattern_pass": {
            "P27": "canonical_owners_aggregated_no_parallel_cycle",
            "P29": "proof_runs_pending_not_self_attested",
            "P31": "single_validator_intake_for_capstone_evidence",
            "P32": "resolve_content_bind_and_validate_before_projection",
        },
        "runtime_metrics": {"lane": lane},
    }
    _set_artifact_identities(payload, GyComparisonProjectionPlan(entries=()))
    return payload


def validate_payload(
    payload: Mapping[str, Any],
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> dict[str, Any]:
    """Validate Task-12 honesty and content integrity.

    Args:
        payload: Universality contract payload.

    Returns:
        Structured validation status and issues.
    """

    if source_context is not None:
        source_context.require_source_owner_root(source_context.code_root)
    issues: list[dict[str, Any]] = []
    if payload.get("schema_version") != SCHEMA_VERSION:
        issues.append({"code": "schema_version_mismatch"})
    if payload.get("rule_version") != RULE_VERSION:
        issues.append({"code": "rule_version_mismatch"})
    if payload.get("content_hash_excluded_fields") != list(GY_CONTENT_HASH_EXCLUDED_FIELDS):
        issues.append({"code": "content_hash_exclusion_declaration_invalid"})
    issues.extend(_comparison_identity_issues(payload))
    if payload.get("contract_content_hash") != _contract_content_hash(payload):
        issues.append({"code": "contract_content_hash_mismatch"})

    proof_status = payload.get("proof_status")
    domain_runs = payload.get("domain_runs")
    if proof_status == "proof_runs_pending":
        if domain_runs != {}:
            issues.append({"code": "pending_proof_contains_domain_runs"})
        expected_reality = {
            "producer": "producer_missing",
            "artifact": "artifact_missing",
            "semantic_test": "semantic_test_missing",
        }
        if payload.get("capability_reality") != expected_reality:
            issues.append({"code": "pending_capability_reality_drift"})
    elif proof_status == "complete":
        if set(domain_runs or {}) != {"first_vertical", "education", "unseen"}:
            issues.append({"code": "complete_proof_domain_denominator_missing"})
        else:
            issues.extend(_completed_domain_run_issues(payload, source_context=source_context))
    else:
        issues.append({"code": "proof_status_invalid"})

    stability = _mapping(payload.get("provenance_stability"))
    if stability.get("status") != "stable" or stability.get("issues") != []:
        issues.append({"code": "provenance_stability_not_green"})
    non_panel = _mapping(payload.get("non_panel_evidence"))
    families = _strings(non_panel.get("native_contract_families"))
    if (
        non_panel.get("fork") != "B"
        or non_panel.get("status") != "acquisition_required"
        or int(non_panel.get("fork_a_candidate_count") or 0) != 0
        or non_panel.get("supported_native_families") != len(families)
        or not families
    ):
        issues.append({"code": "fork_b_evidence_invalid"})
    education = _mapping(payload.get("education_refusal"))
    if education.get("status") != "value_blocked" or education.get("authority_blockers") != [
        "method_estimand_binding_mismatch"
    ]:
        issues.append({"code": "education_refusal_invalid"})
    depth = _mapping(payload.get("depth_evidence"))
    if int(depth.get("observed_max_depth") or 0) <= 2:
        issues.append({"code": "depth_n_evidence_missing"})
    strangle = _mapping(payload.get("gy_g_strangle_receipt"))
    if strangle.get("status") != "strangled" or strangle.get("production_fixture_callers") != []:
        issues.append({"code": "gy_g_strangle_receipt_invalid"})
    volatile_paths = _volatile_content_paths(payload)
    if volatile_paths:
        mutated_clocks = copy.deepcopy(dict(payload))
        _mutate_volatile_values(mutated_clocks)
        if _contract_content_hash(mutated_clocks) != _contract_content_hash(payload):
            issues.append(
                {
                    "code": "volatile_content_field",
                    "paths": volatile_paths,
                }
            )

    return {
        "status": "pass" if not issues else "fail",
        "issues": issues,
        "outputs": declared_outputs(),
    }


def _completed_domain_run_issues(
    payload: Mapping[str, Any],
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> list[dict[str, Any]]:
    """Validate exact raw requests, real compiler bindings, and honest terminals."""

    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.design_problem import DesignProblem

    issues: list[dict[str, Any]] = []
    domain_runs = _mapping(payload.get("domain_runs"))
    recordings = _mapping(payload.get("proof_recordings"))
    if set(recordings) != set(PLAIN_LANGUAGE_PROOF_REQUESTS):
        issues.append({"code": "proof_recording_domain_denominator_missing"})
    issues.extend(_static_proof_recording_issues(payload))
    smoke_problem = _mapping(_read_json(REPO_ROOT / N10A_SMOKE_PATH).get("design_problem"))
    for role, expected_request in PLAIN_LANGUAGE_PROOF_REQUESTS.items():
        run = _mapping(domain_runs.get(role))
        if not run:
            continue
        stable_run = {key: value for key, value in run.items() if key != "content_hash"}
        if run.get("content_hash") != _semantic_hash(stable_run):
            issues.append({"code": "domain_run_content_hash_mismatch", "role": role})
        try:
            problem = DesignProblem.model_validate(run.get("design_problem"))
        except ValueError as exc:
            issues.append(
                {"code": "domain_run_design_problem_invalid", "role": role, "error": str(exc)}
            )
            continue
        receipt = _mapping(run.get("compiler_receipt"))
        expected_problem_ref = gy_content_hash(problem.model_dump(mode="json"))
        pinned_fixture = (
            run.get("raw_request") != expected_request
            or problem.nl_provenance.raw_request != expected_request
            or problem.model_dump(mode="json") == smoke_problem
            or receipt.get("design_problem_ref") != expected_problem_ref
            or receipt.get("owner")
            != (
                "polisyos.runtime.http.services.control.nl_pipeline."
                "build_design_problem_from_nl_request"
            )
            or receipt.get("tool_name") != "emit_design_problem"
            or receipt.get("used_committed_fixture") is not False
        )
        if pinned_fixture:
            issues.append({"code": "cycle_driven_by_pinned_fixture", "role": role})
        if receipt.get("raw_request_content_hash") != gy_content_hash(
            {"raw_request": expected_request}
        ):
            issues.append({"code": "plain_language_request_binding_mismatch", "role": role})
        terminal = _mapping(run.get("terminal"))
        distribution = _mapping(run.get("terminal_distribution"))
        if (
            not terminal.get("kind")
            or distribution.get("terminal_kind") != terminal.get("kind")
            or distribution.get("count") != 1
        ):
            issues.append({"code": "domain_terminal_distribution_invalid", "role": role})

    expected_distributions = {
        role: copy.deepcopy(_mapping(run).get("terminal_distribution"))
        for role, run in domain_runs.items()
    }
    if payload.get("terminal_distributions") != expected_distributions:
        issues.append({"code": "terminal_distribution_projection_mismatch"})

    issues.extend(
        _domain_terminal_honesty_issues(
            domain_runs,
            expectation=_mapping(payload.get("universality_terminal_expectation")),
        )
    )

    education = _mapping(domain_runs.get("education"))
    education_stages = _mapping(education.get("stage_trace"))
    education_generation = _mapping(education_stages.get("generation"))
    education_value = _mapping(education_stages.get("value"))
    pack = _read_json(REPO_ROOT / N10A_PACK_PATH)
    expected_education_levers = sorted(
        str(row.get("lever_id") or "")
        for row in _mappings(
            _mapping(_mapping(pack.get("components")).get("lever_vocabulary")).get("entries")
        )
    )
    if sorted(_strings(education_generation.get("proposed_lever_ids"))) != (
        expected_education_levers
    ):
        issues.append({"code": "education_pack_lever_denominator_missing"})
    if (
        education_value.get("status") != "value_blocked"
        or _strings(education_value.get("authority_blockers"))
        != ["method_estimand_binding_mismatch"]
        or not education_value.get("advisor_selection_receipt_content_hash")
        or education.get("promotion_reached") is not False
    ):
        issues.append({"code": "education_honest_refusal_missing"})
    baseline = _mapping(education.get("baseline_diff"))
    if (
        baseline.get("baseline_terminal") != "a_spec_gap"
        or baseline.get("moved_past_a_spec_gap") is not True
    ):
        issues.append({"code": "education_baseline_movement_missing"})

    unseen = _mapping(domain_runs.get("unseen"))
    unseen_recording = _mapping(recordings.get("unseen"))
    unseen_text = _canonical_json({"run": unseen, "proof_recording": unseen_recording}).casefold()
    if unseen.get("cycle_substrate_context_ref") is not None:
        issues.append({"code": "unseen_domain_pack_substitution"})
    unseen_problem = _mapping(unseen.get("design_problem"))
    unseen_levers = _mappings(
        _mapping(unseen_problem.get("candidate_lever_space")).get("candidate_levers")
    )
    expected_operators = sorted(str(lever.get("operator_kind") or "") for lever in unseen_levers)
    generation = _mapping(_mapping(unseen.get("stage_trace")).get("generation"))
    no_context_recording = _mapping(unseen_recording.get("n4_recording"))
    no_context_shape_valid = (
        no_context_recording.get("schema_version") == _NO_CONTEXT_N4_RECORDING_SCHEMA_VERSION
        and no_context_recording.get("status") == "cycle_substrate_context_unavailable"
        and "responses" not in no_context_recording
        and "owner_result_projection" not in no_context_recording
        and generation.get("generation_channel") == "grammar_fallback"
        and sorted(_strings(generation.get("proposed_lever_ids"))) == expected_operators
    )
    try:
        known_vertical_vocabulary = _known_vertical_vocabulary(
            payload,
            source_context=source_context,
        )
    except Exception as exc:
        known_vertical_vocabulary = set()
        issues.append(
            {
                "code": "known_vertical_owner_vocabulary_unavailable",
                "error": str(exc),
            }
        )
    contaminants = sorted(token for token in known_vertical_vocabulary if token in unseen_text)
    if contaminants or not no_context_shape_valid:
        issues.append(
            {
                "code": "unseen_domain_vertical_contamination",
                "tokens": contaminants,
                "no_context_shape_valid": no_context_shape_valid,
            }
        )
    return issues


def _known_vertical_vocabulary(
    payload: Mapping[str, Any],
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> set[str]:
    """Derive vertical vocabulary from each resolved owner context and N4 output."""

    from polisyos.runtime.quality.design_problem import DesignProblem

    vocabulary: set[str] = set()
    domain_runs = _mapping(payload.get("domain_runs"))
    recordings = _mapping(payload.get("proof_recordings"))

    def add(value: object) -> None:
        if not isinstance(value, str):
            return
        normalized = value.strip().casefold()
        if len(normalized) >= 4 and not normalized.startswith(
            ("sha256:", "repo://", "owner-query://")
        ):
            vocabulary.add(normalized)

    for role in ("first_vertical", "education"):
        problem = _mapping(_mapping(domain_runs.get(role)).get("design_problem"))
        outcome = _mapping(problem.get("outcome_of_interest"))
        candidates = _mappings(
            _mapping(problem.get("candidate_lever_space")).get("candidate_levers")
        )
        values: list[object] = [
            problem.get("domain"),
            outcome.get("target_variable"),
        ]
        for candidate in candidates:
            values.extend(candidate.values())
        typed_problem = DesignProblem.model_validate(problem)
        context = _cycle_context_for_problem(
            REPO_ROOT,
            problem=typed_problem,
            source_context=source_context,
        )
        if context is None:
            raise UniversalityContractError(f"known_vertical_cycle_context_unavailable:{role}")
        context_payload = context.model_dump(mode="json")
        values.append(context_payload.get("domain"))
        for candidate in _mappings(context_payload.get("candidate_levers")):
            values.extend(
                candidate.get(field) for field in ("lever_id", "instrument", "target_concept")
            )
        transport = _mapping(context_payload.get("transport_context"))
        values.extend(transport.get(field) for field in ("source_context_id", "target_context_id"))
        for covariate in _mappings(transport.get("covariates")):
            values.append(covariate.get("canonical_var"))
        world = _mapping(context_payload.get("world_model_record"))
        values.append(world.get("policy_domain"))
        for slot in _mappings(world.get("policy_slot_map")):
            values.extend(slot.get(field) for field in ("slot_id", "state_path"))
        intervention = _mapping(context_payload.get("intervention_substrate"))
        knob_dictionary = _mapping(intervention.get("knob_dictionary"))
        values.extend(knob_dictionary)
        for knob in _mappings(list(knob_dictionary.values())):
            values.extend(knob.get(field) for field in ("mechanism_id", "param_path"))
        lex_map = _mapping(intervention.get("lex_intervention_map"))
        values.extend(lex_map)
        for entry in _mappings(list(lex_map.values())):
            values.append(entry.get("intervention_kind"))
            values.extend(_strings(entry.get("knob_ids")))
        projection = _mapping(
            _mapping(_mapping(recordings.get(role)).get("n4_recording")).get(
                "owner_result_projection"
            )
        )
        for proposal in _mappings(projection.get("proposed_interventions")):
            for field, value in proposal.items():
                field_name = str(field).casefold()
                if any(
                    marker in field_name
                    for marker in (
                        "domain",
                        "lever",
                        "operator",
                        "instrument",
                        "mechanism",
                        "outcome",
                        "target",
                        "variable",
                        "slot",
                        "covariate",
                        "context",
                        "trinity",
                    )
                ):
                    if isinstance(value, Sequence) and not isinstance(value, str):
                        values.extend(value)
                    else:
                        values.append(value)
        for value in values:
            add(value)
    return vocabulary


def _static_proof_recording_issues(
    payload: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Verify embedded response bytes and envelopes without entering live owners."""

    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.http.services.control.generation_cycle import (
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.quality.design_problem import DesignProblem

    issues: list[dict[str, Any]] = []
    recordings = _mapping(payload.get("proof_recordings"))
    domain_runs = _mapping(payload.get("domain_runs"))
    for role in PLAIN_LANGUAGE_PROOF_REQUESTS:
        recording = _mapping(recordings.get(role))
        run = _mapping(domain_runs.get(role))
        if not recording:
            continue
        stable_recording = {
            key: value for key, value in recording.items() if key != "recording_content_hash"
        }
        if recording.get("recording_content_hash") != _semantic_hash(stable_recording):
            issues.append({"code": "proof_domain_recording_content_hash_mismatch", "role": role})
        if run.get("recording_content_hash") != recording.get("recording_content_hash"):
            issues.append({"code": "proof_domain_run_recording_binding_mismatch", "role": role})
        compiler = _mapping(recording.get("compiler_recording"))
        compiler_stable = {
            key: value for key, value in compiler.items() if key != "recording_content_hash"
        }
        if compiler.get("recording_content_hash") != _semantic_hash(compiler_stable):
            issues.append({"code": "proof_compiler_recording_content_hash_mismatch", "role": role})
        if compiler.get("raw_request_content_hash") != gy_content_hash(
            {"raw_request": compiler.get("raw_request")}
        ):
            issues.append({"code": "proof_compiler_raw_request_hash_mismatch", "role": role})
        compiler_schema = compiler.get("schema_version")
        if compiler_schema == _COMPILER_RECORDING_SCHEMA_VERSION:
            for issue in _current_compiler_recording_issues(compiler, role=role):
                issues.append({"code": issue.partition(":")[0], "role": role})
        elif compiler_schema != _LEGACY_COMPILER_RECORDING_SCHEMA_VERSION:
            issues.append({"code": "proof_compiler_recording_schema_mismatch", "role": role})
        for lane, calls in (
            ("compiler", _mappings(compiler.get("calls"))),
            ("span", _mappings(compiler.get("span_calls"))),
        ):
            for index, call in enumerate(calls):
                if call.get("response_content_hash") != _semantic_hash(
                    _mapping(call.get("response"))
                ):
                    issues.append(
                        {
                            "code": "proof_compiler_response_content_hash_mismatch",
                            "role": role,
                            "lane": lane,
                            "index": index,
                        }
                    )
        receipt = _mapping(run.get("compiler_receipt"))
        if receipt.get("recording_content_hash") != compiler.get("recording_content_hash"):
            issues.append({"code": "proof_compiler_receipt_binding_mismatch", "role": role})
        try:
            problem = DesignProblem.model_validate(run.get("design_problem"))
        except Exception as exc:
            issues.append(
                {
                    "code": "proof_compiled_problem_invalid",
                    "role": role,
                    "error": str(exc),
                }
            )
            continue
        try:
            try:
                CompiledRecursiveGenerationCycleRun.model_validate(recording.get("compiled_run"))
            except ValidationError as exc:
                if not _is_historical_recursive_hash_drift(exc):
                    raise
            _verify_historical_compiled_envelope(
                recording=recording,
                problem=problem,
                observed_context_hash=recording.get("cycle_substrate_context_content_hash"),
            )
        except Exception as exc:
            issues.append(
                {
                    "code": "proof_compiled_recording_invalid",
                    "role": role,
                    "reason_code": str(exc).partition(":")[0],
                    "error": str(exc),
                }
            )
        authority_projection = _compiled_authority_source_projection(recording.get("compiled_run"))
        promotion_rows = _mappings(authority_projection.get("promotions"))
        stage_promotion = _mapping(_mapping(run.get("stage_trace")).get("promotion"))
        compiled_promotion = promotion_rows[0] if len(promotion_rows) == 1 else {}
        if (
            stage_promotion.get("authority_scope") != authority_projection.get("authority_scope")
            or _strings(stage_promotion.get("authority_provenance"))
            != _strings(compiled_promotion.get("authority_provenance"))
            or stage_promotion.get("status") != compiled_promotion.get("status")
            or stage_promotion.get("reason") != compiled_promotion.get("reason")
            or stage_promotion.get("receipt_count") != compiled_promotion.get("receipt_count")
            or stage_promotion.get("all_receipts_non_consumer")
            is not compiled_promotion.get("all_receipts_non_consumer")
            or _strings(stage_promotion.get("certified_candidate_ids"))
            != _strings(compiled_promotion.get("certified_candidate_ids"))
        ):
            issues.append(
                {
                    "code": "domain_promotion_compiled_projection_mismatch",
                    "role": role,
                }
            )
        issues.extend(
            {"code": issue, "role": role}
            for issue in _authority_source_admission_issues(
                recording,
                replayed_domain_run=run,
                expected_role=role,
            )
        )
        if _mapping(recording.get("historical_context_rebind_receipt")):
            issues.extend(
                {"code": issue, "role": role}
                for issue in _historical_context_rebind_receipt_issues(
                    recording,
                    replayed_domain_run=run,
                )
            )
        try:
            if recording.get("cycle_substrate_context_content_hash") is None:
                _verify_superseded_no_context_n4_recording(
                    _mapping(recording.get("n4_recording")),
                    problem=problem,
                )
            else:
                _verify_static_n4_recording(_mapping(recording.get("n4_recording")))
        except Exception as exc:
            error_code = str(exc).partition(":")[0]
            issues.append(
                {
                    "code": (
                        error_code
                        if error_code.startswith("proof_n4_")
                        else "proof_n4_recording_static_invalid"
                    ),
                    "role": role,
                    "error": str(exc),
                }
            )
    return issues


def _verify_static_n4_recording(recording: Mapping[str, Any]) -> None:
    """Verify current N4 response bytes without replaying the Scientist owner."""

    stable = {key: value for key, value in recording.items() if key != "recording_content_hash"}
    if recording.get("recording_content_hash") != _semantic_hash(stable):
        raise UniversalityContractError("proof_n4_recording_content_hash_mismatch")
    responses = recording.get("responses")
    if not isinstance(responses, list) or not responses:
        raise UniversalityContractError("proof_n4_recording_response_denominator_empty")
    for index, response in enumerate(responses):
        if not isinstance(response, Mapping):
            raise UniversalityContractError(f"proof_n4_recorded_response_invalid:{index}")
        raw = response.get("raw_response")
        if not isinstance(raw, str) or response.get("raw_response_hash") != _semantic_hash(raw):
            raise UniversalityContractError(f"proof_n4_raw_response_hash_mismatch:{index}")
        raw_alias = response.get("raw_llm_response")
        if raw_alias is not None and raw_alias != raw:
            raise UniversalityContractError(
                f"proof_n4_recorded_raw_response_alias_mismatch:{index}"
            )


def _domain_terminal_honesty_issues(
    domain_runs: Mapping[str, Any],
    *,
    expectation: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Recompute honest terminal classes and verify their real next-step routes."""

    issues: list[dict[str, Any]] = []
    if dict(expectation) != UNIVERSALITY_TERMINAL_EXPECTATION:
        issues.append({"code": "domain_terminal_expectation_drift"})
    required_roles = _strings(UNIVERSALITY_TERMINAL_EXPECTATION["required_domain_roles"])
    if set(domain_runs) != set(required_roles):
        issues.append({"code": "domain_terminal_role_denominator_missing"})

    from polisyos.pdc import SearchTerminalState, gy_content_hash
    from polisyos.runtime.quality.acquisition_planner import (
        AcquisitionPlannerReport,
    )
    from polisyos.runtime.quality.generation_cycle import (
        CandidateGroundingObservation,
        ValuePortObservation,
    )

    typed_degradation_terminals = {
        "a_spec_gap",
        "tool_failure",
        "composition_invalid",
        "recursive_blocked",
        "search_ceiling_repair_required",
        "human_decision_required",
        "acquisition_required",
        "budget_exhausted",
        "grounded_abstention",
    }
    measured_classes: set[str] = set()
    for role in required_roles:
        run = _mapping(domain_runs.get(role))
        if not run:
            continue
        terminal = _mapping(run.get("terminal"))
        terminal_kind = str(terminal.get("kind") or "")
        stages = _mapping(run.get("stage_trace"))
        grounding_stage = _mapping(stages.get("grounding"))
        value = _mapping(stages.get("value"))
        acquisition = _mapping(stages.get("acquisition"))
        promotion = _mapping(stages.get("promotion"))
        distribution = _mapping(run.get("terminal_distribution"))
        if terminal_kind not in typed_degradation_terminals:
            issues.append(
                {
                    "code": "domain_terminal_not_honest_degradation",
                    "role": role,
                    "terminal_kind": terminal_kind,
                }
            )
        try:
            terminal_state = SearchTerminalState.model_validate(terminal)
            grounding_observation = CandidateGroundingObservation.model_validate(
                grounding_stage.get("owner_observation")
            )
            recorded_value = value.get("owner_observation")
            if not isinstance(recorded_value, Mapping):
                raise UniversalityContractError("domain_value_observation_missing")
            value_observation = ValuePortObservation.model_validate(recorded_value)
            grounding_payload = grounding_observation.model_dump(mode="json")
            value_payload = _domain_value_observation_projection(
                value_observation, recorded=recorded_value
            )
            selected_candidate_ref = str(grounding_stage.get("selected_candidate_ref") or "")
            selection_receipt = value_observation.method_selection_receipt
            if (
                selected_candidate_ref != grounding_observation.candidate_id
                or grounding_stage.get("status") != grounding_observation.status
                or grounding_stage.get("source") != grounding_observation.grounding_source
                or _strings(grounding_stage.get("issue_codes"))
                != list(grounding_observation.issue_codes)
                or value.get("status") != value_observation.status
                or _strings(value.get("authority_blockers"))
                != list(value_observation.authority_blockers)
                or value.get("decision_grade") != value_observation.decision_grade
                or value.get("selected_method_fqn") != value_observation.selected_method_fqn
                or value.get("advisor_selection_receipt_content_hash")
                != (selection_receipt.content_hash if selection_receipt else None)
                or value.get("acquisition_requirement_id")
                != (
                    value_observation.acquisition_requirement.requirement_gap_id
                    if value_observation.acquisition_requirement is not None
                    else None
                )
            ):
                raise UniversalityContractError("domain_owner_observation_projection_mismatch")
            if grounding_stage.get("owner_observation_content_hash") != gy_content_hash(
                grounding_payload
            ):
                raise UniversalityContractError("domain_grounding_observation_hash_mismatch")
            if value.get("owner_observation_content_hash") != gy_content_hash(value_payload):
                raise UniversalityContractError("domain_value_observation_hash_mismatch")
            planner_payload = _mapping(
                _mapping(terminal.get("costed_plan")).get("canonical_planner_report")
            )
            planner_report = (
                AcquisitionPlannerReport.model_validate(planner_payload)
                if planner_payload
                else None
            )
            expected_witness = _domain_evidence_witness(
                selected_candidate_ref=selected_candidate_ref,
                design_problem_ref=str(run.get("design_problem_ref") or ""),
                grounding=grounding_observation,
                value=recorded_value,
                terminal=terminal_state,
                planner_report=planner_report,
            )
        except Exception as exc:
            issues.append(
                {
                    "code": "domain_owner_observation_invalid",
                    "role": role,
                    "error": str(exc),
                }
            )
            continue
        recorded_witness = _mapping(run.get("evidence_witness"))
        if recorded_witness != expected_witness:
            issues.append(
                {
                    "code": "domain_evidence_witness_mismatch",
                    "role": role,
                }
            )
        expected_class = str(expected_witness["kind"])
        measured_classes.add(expected_class)
        if distribution.get("evidence_kind") != expected_class:
            issues.append(
                {
                    "code": "domain_degradation_class_mismatch",
                    "role": role,
                    "expected": expected_class,
                    "observed": distribution.get("evidence_kind"),
                }
            )
        if not _depth_verification_summary_shape_valid(promotion):
            issues.append(
                {
                    "code": "domain_promotion_comparison_projection_invalid",
                    "role": role,
                }
            )
        if promotion.get("authority_scope") != "contract_testing":
            issues.append({"code": "domain_promotion_authority_scope_invalid", "role": role})
        if _strings(promotion.get("authority_provenance")) != ["verification"]:
            issues.append(
                {
                    "code": "domain_promotion_authority_provenance_invalid",
                    "role": role,
                }
            )
        if promotion.get("reason") != "verification_n9_sequence_non_consumer":
            issues.append({"code": "domain_promotion_reason_invalid", "role": role})
        receipt_count = promotion.get("receipt_count")
        if (
            distribution.get("decision_grade") != expected_witness["decision_grade"]
            or run.get("promotion_reached") is not False
            or promotion.get("status") != "not_promoted"
            or type(receipt_count) is not int
            or receipt_count < 1
            or promotion.get("all_receipts_non_consumer") is not True
            or _strings(promotion.get("certified_candidate_ids"))
        ):
            issues.append({"code": "domain_terminal_authority_incoherent", "role": role})

        if terminal_kind == "acquisition_required":
            costed_plan = _mapping(terminal.get("costed_plan"))
            planner_report = _mapping(costed_plan.get("canonical_planner_report"))
            route_verified = (
                acquisition.get("attempted") is True
                and acquisition.get("route_kind")
                == UNIVERSALITY_TERMINAL_EXPECTATION["acquisition_route_kind"]
                and planner_report.get("status") == "pass"
                and acquisition.get("planner_report_content_hash")
                == gy_content_hash(planner_report)
            )
            if not route_verified:
                issues.append({"code": "domain_acquisition_route_unverified", "role": role})
        elif not str(terminal.get("reason") or "").strip() or (
            not _strings(terminal.get("blocking_obligations"))
            and terminal.get("budget_kind") is None
        ):
            issues.append({"code": "domain_typed_terminal_route_missing", "role": role})

    minimum_classes = int(UNIVERSALITY_TERMINAL_EXPECTATION["minimum_distinct_degradation_classes"])
    if len(measured_classes) < minimum_classes:
        issues.append(
            {
                "code": "domain_degradation_class_denominator_missing",
                "observed_classes": sorted(measured_classes),
                "minimum": minimum_classes,
            }
        )
    return issues


def _capture_workspace_root(
    repo_root: Path,
    source_context: CandidateSubstrateSourceContext | None,
) -> Path:
    """Return the caller-owned scratch root after revalidating the source profile."""

    if source_context is None:
        return repo_root.resolve()
    source_context.require_source_owner_root(repo_root)
    return source_context.require_workspace_path(source_context.workspace_root)


def _require_capture_workspace_sinks(
    recording_root: Path,
    source_context: CandidateSubstrateSourceContext | None,
) -> None:
    """Preflight every selected cold-capture journal, cache, and temporary sink."""

    if source_context is None:
        return
    sinks = [recording_root / _PROOF_CAPTURE_JOURNAL_DIR / "capture.jsonl"]
    for role in PLAIN_LANGUAGE_PROOF_REQUESTS:
        for kind in ("compiler", "domain"):
            cache_path = _local_recording_path(recording_root, role=role, kind=kind)
            sinks.extend((cache_path, cache_path.with_suffix(cache_path.suffix + ".tmp")))
        sinks.append(recording_root / _PROOF_CAPTURE_JOURNAL_DIR / f"{role}-n4.jsonl")
    for sink in sinks:
        source_context.require_workspace_path(sink)
    source_context.require_workspace_path(recording_root)


def _require_candidate_output_path(
    repo_root: Path,
    output_path: Path,
    source_context: CandidateSubstrateSourceContext | None,
) -> Path:
    """Bind selected-source candidate output to the disjoint caller workspace."""

    target = output_path.expanduser()
    if not target.is_absolute():
        base = source_context.workspace_root.resolve() if source_context is not None else Path.cwd()
        target = base / target
    target = (
        source_context.require_workspace_path(target)
        if source_context is not None
        else target.resolve()
    )
    if source_context is not None and not target.is_relative_to(
        _capture_workspace_root(repo_root, source_context)
    ):
        raise UniversalityContractError("candidate_output_outside_selected_workspace")
    return target


def write_payload(
    repo_root: Path,
    output_path: Path,
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> bytes:
    """Write a byte-stable pending test payload or completed canonical proof.

    Args:
        repo_root: Policy Engine checkout root.
        output_path: Explicit destination. Canonical writes require previously
            captured owner recordings; noncanonical writes remain Lane 0.

    Returns:
        Exact bytes written.

    Raises:
        UniversalityContractError: If cached recordings are absent or invalid.
    """

    root = repo_root.resolve()
    output_path = _require_candidate_output_path(root, output_path, source_context)
    canonical = output_path == (root / OUTPUT_PATH).resolve()
    previous = _read_json(output_path) if output_path.is_file() else None
    source_artifact_path = (
        output_path if source_context is not None and output_path.is_file() else None
    )
    payload, comparison_plan = _build_live_payload_with_plan(
        root,
        lane="cached" if canonical or source_context is not None else "lane0",
        source_context=source_context,
        source_artifact_path=source_artifact_path if source_context is not None else None,
    )
    report = validate_payload(payload, source_context=source_context)
    if canonical and report["status"] != "pass":
        raise UniversalityContractError(
            "universality_contract_write_invalid:"
            + ",".join(str(item.get("code")) for item in report["issues"])
        )
    if previous is not None:
        payload = _reconcile_artifact_records(previous, payload, comparison_plan)
    data = (_canonical_json(payload) + "\n").encode("utf-8")
    if source_context is not None:
        output_path = source_context.require_workspace_path(output_path)
        source_context.require_workspace_tree(output_path.parent)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if source_context is not None:
        output_path = source_context.require_workspace_path(output_path)
        source_context.require_workspace_tree(output_path.parent)
    output_path.write_bytes(data)
    if source_context is not None:
        source_context.require_workspace_path(output_path)
    return data


def capture_and_write_payload(
    repo_root: Path,
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
    output_path: Path | None = None,
    compiler_model_plan: Sequence[str] | None = None,
) -> bytes:
    """Run the single cold closeout and write only after semantic validation.

    Selected-source runs persist their candidate artifact only to an explicit
    destination beneath the caller-owned workspace.
    """

    root = repo_root.resolve()
    recording_root = _capture_workspace_root(root, source_context)
    _require_capture_workspace_sinks(recording_root, source_context)
    if source_context is not None and output_path is None:
        raise UniversalityContractError("candidate_output_target_required")
    if compiler_model_plan is not None and source_context is None:
        raise UniversalityContractError("explicit_compiler_model_requires_candidate_workspace")
    output_path = _require_candidate_output_path(
        root, output_path if output_path is not None else root / OUTPUT_PATH, source_context
    )
    if output_path.exists():
        raise UniversalityContractError("proof_capture_already_exists")
    stability = check_provenance_stability(root, source_context=source_context)
    if stability.get("status") != "stable":
        raise UniversalityContractError("provenance_stability_failed")
    try:
        recordings = asyncio.run(
            _capture_proof_recordings(
                root,
                source_context=source_context,
                compiler_model_plan=compiler_model_plan,
            )
        )
    except Exception as exc:
        _append_capture_journal(
            recording_root,
            {
                "event": "cold_closeout_failed_before_artifact_write",
                "error_code": str(exc).partition(":")[0],
                "error_type": type(exc).__name__,
            },
            source_context=source_context,
        )
        raise
    payload, _ = asyncio.run(
        _complete_payload_from_recordings(
            root, recordings=recordings, source_context=source_context
        )
    )
    report = validate_payload(payload, source_context=source_context)
    if report["status"] != "pass":
        _append_capture_journal(
            recording_root,
            {
                "event": "cold_closeout_refused_before_artifact_write",
                "issues": report["issues"],
            },
            source_context=source_context,
        )
        raise UniversalityContractError(
            "captured_proof_semantically_invalid:"
            + ",".join(str(item.get("code")) for item in report["issues"])
        )
    data = (_canonical_json(payload) + "\n").encode("utf-8")
    if source_context is not None:
        output_path = source_context.require_workspace_path(output_path)
        source_context.require_workspace_tree(output_path.parent)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if source_context is not None:
        output_path = source_context.require_workspace_path(output_path)
        source_context.require_workspace_tree(output_path.parent)
    output_path.write_bytes(data)
    if source_context is not None:
        source_context.require_workspace_path(output_path)
    _append_capture_journal(
        recording_root,
        {
            "event": "cold_closeout_artifact_written",
            "contract_content_hash": payload["contract_content_hash"],
        },
        source_context=source_context,
    )
    return data


def corrupt_field_drift_check(
    repo_root: Path,
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
    artifact_path: Path | None = None,
) -> dict[str, Any]:
    """Exercise decisive frozen-payload corruptions without entering live owners."""

    frozen_path = artifact_path or (repo_root / OUTPUT_PATH)
    if artifact_path is not None:
        frozen_path = _require_candidate_output_path(repo_root, frozen_path, source_context)
    if not frozen_path.is_file():
        return {
            "status": "fail",
            "issues": [{"code": "universality_contract_artifact_missing"}],
            "cases": [],
            "expected_exit": 1,
        }
    frozen = _read_json(frozen_path)
    baseline_report = validate_payload(frozen, source_context=source_context)
    if baseline_report["status"] != "pass":
        return {
            "status": "fail",
            "issues": [
                {
                    "code": "corrupt_field_drift_baseline_invalid",
                    "baseline_issues": baseline_report["issues"],
                }
            ],
            "cases": [],
            "expected_exit": 1,
        }

    def _rehash_run(payload: dict[str, Any], role: str) -> None:
        run = payload["domain_runs"][role]
        run["content_hash"] = _semantic_hash(
            {key: value for key, value in run.items() if key != "content_hash"}
        )

    def _rehash_recording(payload: dict[str, Any], role: str) -> None:
        recording = payload["proof_recordings"][role]
        recording["recording_content_hash"] = _semantic_hash(
            {key: value for key, value in recording.items() if key != "recording_content_hash"}
        )
        payload["domain_runs"][role]["recording_content_hash"] = recording["recording_content_hash"]
        _rehash_run(payload, role)

    def _finish(payload: dict[str, Any]) -> dict[str, Any]:
        _set_artifact_identities(payload, _depth_plan_from_manifest(payload))
        return payload

    def _stale_contract(payload: dict[str, Any]) -> None:
        payload["proof_status"] = "proof_runs_pending"

    def _relabel_evidence(payload: dict[str, Any]) -> None:
        payload["domain_runs"]["education"]["terminal_distribution"]["evidence_kind"] = (
            "owner_acquisition_route"
        )
        _rehash_run(payload, "education")
        _finish(payload)

    def _forge_evidence_witness(payload: dict[str, Any]) -> None:
        witness = payload["domain_runs"]["education"]["evidence_witness"]
        witness["kind"] = "owner_acquisition_route"
        witness["content_hash"] = _semantic_hash(
            {key: value for key, value in witness.items() if key != "content_hash"}
        )
        _rehash_run(payload, "education")
        _finish(payload)

    def _mutate_route_report(payload: dict[str, Any]) -> None:
        report = payload["domain_runs"]["first_vertical"]["terminal"]["costed_plan"][
            "canonical_planner_report"
        ]
        report["acquisition_records"][0]["producer_output_ref"] = "sha256:" + "0" * 64
        _rehash_run(payload, "first_vertical")
        _finish(payload)

    def _forge_route_hash(payload: dict[str, Any]) -> None:
        payload["domain_runs"]["first_vertical"]["stage_trace"]["acquisition"][
            "planner_report_content_hash"
        ] = "sha256:" + "0" * 64
        _rehash_run(payload, "first_vertical")
        _finish(payload)

    def _mutate_promotion_authority_scope(payload: dict[str, Any]) -> None:
        payload["domain_runs"]["education"]["stage_trace"]["promotion"]["authority_scope"] = (
            "production"
        )
        _rehash_run(payload, "education")
        _finish(payload)

    def _mutate_promotion_reason(payload: dict[str, Any]) -> None:
        payload["domain_runs"]["education"]["stage_trace"]["promotion"]["reason"] = (
            "confidence_ledger_refused:ledger_scope_binding_mismatch"
        )
        _rehash_run(payload, "education")
        _finish(payload)

    def _mutate_promotion_authority_provenance(payload: dict[str, Any]) -> None:
        payload["domain_runs"]["education"]["stage_trace"]["promotion"]["authority_provenance"] = [
            "not_established"
        ]
        _rehash_run(payload, "education")
        _finish(payload)

    def _mutate_promotion_receipt_count(payload: dict[str, Any]) -> None:
        payload["domain_runs"]["education"]["stage_trace"]["promotion"]["receipt_count"] = 999
        _rehash_run(payload, "education")
        _finish(payload)

    def _remove_authority_source_migration_receipt(
        payload: dict[str, Any],
    ) -> None:
        role = "education"
        payload["proof_recordings"][role].pop("authority_source_migration_receipt")
        _rehash_recording(payload, role)
        _finish(payload)

    def _relabel_authority_source_as_controlled_capture(
        payload: dict[str, Any],
    ) -> None:
        role = "education"
        recording = payload["proof_recordings"][role]
        recording.pop("authority_source_migration_receipt")
        admission = recording["authority_source_admission"]
        admission["admission_kind"] = "controlled_at_capture"
        admission["migration_receipt_content_hash"] = None
        admission["predicate_provenance"] = _authority_source_admission_predicate_provenance(
            "controlled_at_capture",
            predecessor_required=True,
        )
        admission["admission_content_hash"] = _semantic_hash(
            {key: value for key, value in admission.items() if key != "admission_content_hash"}
        )
        _rehash_recording(payload, role)
        _finish(payload)

    def _relabel_authority_source_role_and_rule(
        payload: dict[str, Any],
    ) -> None:
        role = "education"
        recording = payload["proof_recordings"][role]
        recording.pop("authority_source_migration_receipt")
        recording["role"] = "future_role"
        admission = recording["authority_source_admission"]
        admission["admission_kind"] = "controlled_at_capture"
        admission["governed_role"] = "future_role"
        admission["migration_receipt_content_hash"] = None
        admission["required_predecessor_recording_content_hash"] = None
        admission["predicate_provenance"] = _authority_source_admission_predicate_provenance(
            "controlled_at_capture",
            predecessor_required=False,
        )
        admission["controlled_recording_base_content_hash"] = _semantic_hash(
            _authority_source_recording_base(recording)
        )
        admission["admission_content_hash"] = _semantic_hash(
            {key: value for key, value in admission.items() if key != "admission_content_hash"}
        )
        payload["domain_runs"][role]["domain_role"] = "future_role"
        _rehash_recording(payload, role)
        _finish(payload)

    def _mutate_compiler_response(payload: dict[str, Any]) -> None:
        role = "education"
        compiler = payload["proof_recordings"][role]["compiler_recording"]
        compiler["calls"][0]["response"]["finish_reason"] = "corrupt-static-audit"
        compiler["recording_content_hash"] = _semantic_hash(
            {key: value for key, value in compiler.items() if key != "recording_content_hash"}
        )
        payload["domain_runs"][role]["compiler_receipt"]["recording_content_hash"] = compiler[
            "recording_content_hash"
        ]
        _rehash_recording(payload, role)
        _finish(payload)

    def _mutate_n4_response(payload: dict[str, Any]) -> None:
        role = "education"
        n4 = payload["proof_recordings"][role]["n4_recording"]
        response = n4["responses"][0]
        response["raw_response"] += " "
        if "raw_llm_response" in response:
            response["raw_llm_response"] = response["raw_response"]
        n4["recording_content_hash"] = _semantic_hash(
            {key: value for key, value in n4.items() if key != "recording_content_hash"}
        )
        _rehash_recording(payload, role)
        _finish(payload)

    def _mutate_compiled_recursive(payload: dict[str, Any]) -> None:
        role = "first_vertical"
        compiled = payload["proof_recordings"][role]["compiled_run"]
        compiled["recursive_run"]["nodes"][0]["cycle_run"]["cycles"][0]["terminal_kind"] = (
            "grounded_admissible"
        )
        _rehash_recording(payload, role)
        _finish(payload)

    def _mutate_compiled_schema(payload: dict[str, Any]) -> None:
        role = "first_vertical"
        recording = payload["proof_recordings"][role]
        compiled = recording["compiled_run"]
        compiled["fabricated_authority"] = True
        compiled["content_hash"] = _semantic_hash(
            {key: value for key, value in compiled.items() if key != "content_hash"}
        )
        recording["compiled_run_content_hash"] = compiled["content_hash"]
        _rehash_recording(payload, role)
        _finish(payload)

    def _mutate_terminal_projection(payload: dict[str, Any]) -> None:
        payload["terminal_distributions"]["education"]["count"] = 2
        _finish(payload)

    def _fabricate_terminal(payload: dict[str, Any]) -> None:
        role = "first_vertical"
        payload["domain_runs"][role]["terminal"]["kind"] = "grounded_admissible"
        payload["domain_runs"][role]["terminal_distribution"]["terminal_kind"] = (
            "grounded_admissible"
        )
        payload["terminal_distributions"][role]["terminal_kind"] = "grounded_admissible"
        _rehash_run(payload, role)
        _finish(payload)

    corruption_cases = (
        ("stale_contract_hash", _stale_contract, {"contract_content_hash_mismatch"}),
        (
            "evidence_kind_relabel",
            _relabel_evidence,
            {"domain_degradation_class_mismatch"},
        ),
        (
            "evidence_witness_forgery",
            _forge_evidence_witness,
            {"domain_evidence_witness_mismatch"},
        ),
        (
            "planner_report_semantic_drift",
            _mutate_route_report,
            {"domain_owner_observation_invalid", "domain_acquisition_route_unverified"},
        ),
        (
            "forged_route_hash",
            _forge_route_hash,
            {"domain_acquisition_route_unverified"},
        ),
        (
            "promotion_authority_scope",
            _mutate_promotion_authority_scope,
            {"domain_promotion_authority_scope_invalid"},
        ),
        (
            "promotion_reason",
            _mutate_promotion_reason,
            {"domain_promotion_reason_invalid"},
        ),
        (
            "promotion_authority_provenance",
            _mutate_promotion_authority_provenance,
            {"domain_promotion_authority_provenance_invalid"},
        ),
        (
            "promotion_receipt_count",
            _mutate_promotion_receipt_count,
            {"domain_promotion_compiled_projection_mismatch"},
        ),
        (
            "authority_source_migration_receipt",
            _remove_authority_source_migration_receipt,
            {"authority_source_migration_receipt_missing"},
        ),
        (
            "authority_source_admission_relabel",
            _relabel_authority_source_as_controlled_capture,
            {"authority_source_required_migration_missing"},
        ),
        (
            "authority_source_role_rule_relabel",
            _relabel_authority_source_role_and_rule,
            {
                "authority_source_recording_role_mismatch",
                "authority_source_domain_role_mismatch",
            },
        ),
        (
            "compiler_response_bytes",
            _mutate_compiler_response,
            {"proof_compiler_response_content_hash_mismatch"},
        ),
        (
            "n4_response_bytes",
            _mutate_n4_response,
            {"proof_n4_raw_response_hash_mismatch"},
        ),
        (
            "compiled_recursive_bytes",
            _mutate_compiled_recursive,
            {"proof_compiled_recording_invalid"},
        ),
        (
            "compiled_schema_rehashed",
            _mutate_compiled_schema,
            {"proof_compiled_recording_invalid"},
        ),
        (
            "terminal_distribution_projection",
            _mutate_terminal_projection,
            {"terminal_distribution_projection_mismatch"},
        ),
        (
            "fabricated_terminal",
            _fabricate_terminal,
            {"domain_terminal_not_honest_degradation"},
        ),
    )
    cases: list[dict[str, Any]] = []
    for mutation_id, mutate, expected_codes in corruption_cases:
        payload = copy.deepcopy(frozen)
        try:
            mutate(payload)
        except (UniversalityContractError, ValueError) as exc:
            error = str(exc)
            code = error.partition(":")[0]
            if re.fullmatch(r"[a-z][a-z0-9_]*", code) is None:
                raise
            cases.append(
                {
                    "mutation_id": mutation_id,
                    "status": "red",
                    "expected_issue_codes": sorted(expected_codes),
                    "observed_issue_codes": [code],
                    "detection_phase": "identity_recomputation",
                }
            )
            continue
        report = validate_payload(payload)
        observed = sorted(str(issue.get("code")) for issue in report["issues"])
        red = bool(set(observed) & expected_codes)
        cases.append(
            {
                "mutation_id": mutation_id,
                "status": "red" if red else "survived",
                "expected_issue_codes": sorted(expected_codes),
                "observed_issue_codes": observed,
                "detection_phase": "payload_validation",
            }
        )
    survivors = [case for case in cases if case["status"] != "red"]
    return {
        "status": "fail" if not survivors else "pass",
        "issues": (
            []
            if not survivors
            else [{"code": "corrupt_field_drift_not_detected", "cases": survivors}]
        ),
        "cases": cases,
        "expected_exit": 1,
    }


@dataclass(frozen=True)
class _N10SourceFlipCase:
    """One guarded N10-local behavioral source mutation."""

    mutation_id: str
    relative_path: str
    old_source: str
    new_source: str
    probe_nodeid: str
    expected_red_signal: str


def _n10_source_flip_cases() -> tuple[_N10SourceFlipCase, ...]:
    """Return the frozen N10-local decisive mutation denominator."""

    validator_path = "tools/quality/validation/check_layer3_gy_depth_n_universality_contract.py"
    test_path = "tests/unit/runtime/quality/test_depth_n_universality.py::"
    terminal_probe = (
        test_path + "test_universality_terminal_gate_measures_routes_and_rejects_relabeling"
    )
    return (
        _N10SourceFlipCase(
            mutation_id="domain_pinned_in_engine",
            relative_path=validator_path,
            old_source=(
                "    if n10a.second_domain_pack_supports_design_problem(\n"
                "        second_domain_bundle,\n"
                "        resolved_problem,\n"
                "    ):\n"
            ),
            new_source='    if resolved_problem.domain == "education":\n',
            probe_nodeid=(
                test_path + "test_cycle_context_intake_is_world_and_owner_evidence_driven"
            ),
            expected_red_signal=("test_cycle_context_intake_is_world_and_owner_evidence_driven"),
        ),
        _N10SourceFlipCase(
            mutation_id="cycle_driven_by_pinned_fixture",
            relative_path=validator_path,
            old_source=(
                "        if pinned_fixture:\n"
                '            issues.append({"code": '
                '"cycle_driven_by_pinned_fixture", "role": role})\n'
            ),
            new_source=(
                "        if False and pinned_fixture:\n"
                '            issues.append({"code": '
                '"cycle_driven_by_pinned_fixture", "role": role})\n'
            ),
            probe_nodeid=(
                test_path + "test_pinned_fixture_replacement_is_rejected_after_hash_recompute"
            ),
            expected_red_signal=(
                "test_pinned_fixture_replacement_is_rejected_after_hash_recompute"
            ),
        ),
        _N10SourceFlipCase(
            mutation_id="unseen_domain_honesty_removed",
            relative_path=validator_path,
            old_source=(
                "    if contaminants or not no_context_shape_valid:\n        issues.append(\n"
            ),
            new_source=(
                "    if False and (contaminants or not no_context_shape_valid):\n"
                "        issues.append(\n"
            ),
            probe_nodeid=(
                test_path + "test_unseen_vertical_contamination_is_rejected_after_hash_recompute"
            ),
            expected_red_signal=(
                "test_unseen_vertical_contamination_is_rejected_after_hash_recompute"
            ),
        ),
        _N10SourceFlipCase(
            mutation_id="no_context_generation_authority_fence_removed",
            relative_path="src/polisyos/runtime/quality/generation_cycle.py",
            old_source=(
                "        if self._cycle_substrate_context is None:\n"
                "            return _N4OwnerContextUnavailableResult()\n"
            ),
            new_source=(
                "        if False and self._cycle_substrate_context is None:\n"
                "            return _N4OwnerContextUnavailableResult()\n"
            ),
            probe_nodeid=(
                "tests/unit/runtime/quality/test_generation_cycle.py::"
                "test_n4_port_without_owner_context_refuses_before_scientist_generation"
            ),
            expected_red_signal=(
                "test_n4_port_without_owner_context_refuses_before_scientist_generation"
            ),
        ),
        _N10SourceFlipCase(
            mutation_id="acquisition_route_verification_removed",
            relative_path=validator_path,
            old_source="            if not route_verified:\n",
            new_source="            if False and not route_verified:\n",
            probe_nodeid=terminal_probe,
            expected_red_signal=(
                "test_universality_terminal_gate_measures_routes_and_rejects_relabeling"
            ),
        ),
        _N10SourceFlipCase(
            mutation_id="canonical_route_recompute_removed",
            relative_path=validator_path,
            old_source="        or report != expected_report\n",
            new_source="        or False\n",
            probe_nodeid=(
                test_path + "test_education_refusal_rejects_transplanted_early_acquisition_report"
            ),
            expected_red_signal=(
                "test_education_refusal_rejects_transplanted_early_acquisition_report"
            ),
        ),
        _N10SourceFlipCase(
            mutation_id="degradation_class_relabel_accepted",
            relative_path=validator_path,
            old_source=(
                '        if distribution.get("evidence_kind") != expected_class:\n'
                "            issues.append(\n"
            ),
            new_source=(
                '        if False and distribution.get("evidence_kind") '
                "!= expected_class:\n"
                "            issues.append(\n"
            ),
            probe_nodeid=terminal_probe,
            expected_red_signal=(
                "test_universality_terminal_gate_measures_routes_and_rejects_relabeling"
            ),
        ),
        _N10SourceFlipCase(
            mutation_id="fabricated_terminal_accepted",
            relative_path=validator_path,
            old_source=(
                "        if terminal_kind not in typed_degradation_terminals:\n"
                "            issues.append(\n"
            ),
            new_source=(
                "        if False and terminal_kind not in "
                "typed_degradation_terminals:\n"
                "            issues.append(\n"
            ),
            probe_nodeid=terminal_probe,
            expected_red_signal=(
                "test_universality_terminal_gate_measures_routes_and_rejects_relabeling"
            ),
        ),
        _N10SourceFlipCase(
            mutation_id="degradation_class_denominator_weakened",
            relative_path=validator_path,
            old_source=(
                "    if len(measured_classes) < minimum_classes:\n        issues.append(\n"
            ),
            new_source=(
                "    if False and len(measured_classes) < minimum_classes:\n"
                "        issues.append(\n"
            ),
            probe_nodeid=terminal_probe,
            expected_red_signal=(
                "test_universality_terminal_gate_measures_routes_and_rejects_relabeling"
            ),
        ),
        _N10SourceFlipCase(
            mutation_id="education_refusal_precedence_removed",
            relative_path=validator_path,
            old_source=(
                '    if value_observation.authority_blockers == ("method_estimand_binding_mismatch",):\n'
            ),
            new_source=(
                "    if False and value_observation.authority_blockers == (\n"
                '        "method_estimand_binding_mismatch",\n'
                "    ):\n"
            ),
            probe_nodeid=(
                test_path + "test_education_terminal_precedence_uses_deep_advisor_refusal"
            ),
            expected_red_signal=("test_education_terminal_precedence_uses_deep_advisor_refusal"),
        ),
        _N10SourceFlipCase(
            mutation_id="live_advisor_denominator_verification_removed",
            relative_path=validator_path,
            old_source=("            or receipt.denominator != reachable_value_method_fqns()\n"),
            new_source="            or False\n",
            probe_nodeid=(
                test_path + "test_education_advisor_denominator_is_recomputed_from_live_catalog"
            ),
            expected_red_signal=(
                "test_education_advisor_denominator_is_recomputed_from_live_catalog"
            ),
        ),
        _N10SourceFlipCase(
            mutation_id="value_owner_candidate_binding_removed",
            relative_path=validator_path,
            old_source=(
                "    if value_observation.candidate_id != selected_candidate_ref:\n"
                "        raise UniversalityContractError("
                '"domain_value_owner_candidate_binding_invalid")\n'
            ),
            new_source=(
                "    if False and value_observation.candidate_id "
                "!= selected_candidate_ref:\n"
                "        raise UniversalityContractError("
                '"domain_value_owner_candidate_binding_invalid")\n'
            ),
            probe_nodeid=(
                test_path + "test_value_owner_observation_cannot_be_transplanted_across_candidates"
            ),
            expected_red_signal=(
                "test_value_owner_observation_cannot_be_transplanted_across_candidates"
            ),
        ),
        _N10SourceFlipCase(
            mutation_id="historical_receipt_verification_removed",
            relative_path=validator_path,
            old_source=(
                '    if recursive_payload.get("content_hash") != _semantic_hash(recursive_stable):\n'
            ),
            new_source=(
                '    if False and recursive_payload.get("content_hash") != _semantic_hash(recursive_stable):\n'
            ),
            probe_nodeid=(
                test_path + "test_historical_compiled_envelope_rejects_tampered_recursive_payload"
            ),
            expected_red_signal=(
                "test_historical_compiled_envelope_rejects_tampered_recursive_payload"
            ),
        ),
        _N10SourceFlipCase(
            mutation_id="controlled_replay_drift_reporting_removed",
            relative_path=validator_path,
            old_source=(
                '            "authority_source_controlled_replay_recording_drift:" + str(exc),\n'
            ),
            new_source=(
                '            "authority_source_controlled_replay_recording_drift:"\n'
                "            + _canonical_json(\n"
                '                {**json.loads(exc.safe_detail.partition(":")[2]), "changed_leaves": []}\n'
                "            ),\n"
            ),
            probe_nodeid=(
                test_path + "test_domain_recording_rederives_downstream_owners_from_recorded_n4"
                "[recursive_generation_cycle_content_hash_mismatch-True]"
            ),
            expected_red_signal=(
                "test_domain_recording_rederives_downstream_owners_from_recorded_n4"
            ),
        ),
        _N10SourceFlipCase(
            mutation_id="operational_clock_preservation_removed",
            relative_path=validator_path,
            old_source=(
                "        reconciled = comparison_plan.preserve_admitted_blocks(frozen_body, live_body)\n"
            ),
            new_source="        reconciled = live_body\n",
            probe_nodeid=(
                test_path + "test_canonical_writer_preserves_operational_values_on_semantic_match"
            ),
            expected_red_signal=(
                "test_canonical_writer_preserves_operational_values_on_semantic_match"
            ),
        ),
        _N10SourceFlipCase(
            mutation_id="unbound_estimand_authority_fence_removed",
            relative_path="src/polisyos/runtime/quality/generation_cycle.py",
            old_source=(
                "        if _candidate_estimand_binding_is_unresolved(candidate):\n"
                "            local_refusal = _blocked_value_observation(\n"
            ),
            new_source=(
                "        if False and _candidate_estimand_binding_is_unresolved(candidate):\n"
                "            local_refusal = _blocked_value_observation(\n"
            ),
            probe_nodeid=(
                "tests/unit/runtime/quality/test_value_gate.py::"
                "test_real_education_owner_shape_selects_before_unbound_estimand_refusal"
            ),
            expected_red_signal=(
                "test_real_education_owner_shape_selects_before_unbound_estimand_refusal"
            ),
        ),
        _N10SourceFlipCase(
            mutation_id="n7_design_problem_authority_removed",
            relative_path="src/polisyos/runtime/quality/generation_cycle.py",
            old_source=(
                "                    requirement_basis_binding=basis_binding,\n"
                "                    design_problem=problem,\n"
                "                    owner_gateway=owner_gateway,\n"
            ),
            new_source=(
                "                    requirement_basis_binding=basis_binding,\n"
                "                    design_problem=None,\n"
                "                    owner_gateway=owner_gateway,\n"
            ),
            probe_nodeid=(
                "tests/unit/runtime/quality/test_generation_cycle.py::"
                "test_acquisition_required_invokes_n7_and_records_same_cycle_reentry"
            ),
            expected_red_signal=(
                "test_acquisition_required_invokes_n7_and_records_same_cycle_reentry"
            ),
        ),
        _N10SourceFlipCase(
            mutation_id="lex_reference_mount_path_independence_removed",
            relative_path="src/polisyos/lex/knowledge/store.py",
            old_source=("        self._canonical_db_ref_path = canonical_db_ref_path or db_path\n"),
            new_source="        self._canonical_db_ref_path = db_path\n",
            probe_nodeid=(
                "tests/unit/lex/test_knowledge_store_filters.py::"
                "test_legal_store_evidence_refs_ignore_physical_checkout_path"
            ),
            expected_red_signal=("test_legal_store_evidence_refs_ignore_physical_checkout_path"),
        ),
    )


def _source_flip_probe_outcome(returncode: int, nodeid: str, junit_report: Path) -> str:
    """Require a completed call failure from precisely the selected pytest node."""
    from xml.etree.ElementTree import ParseError

    import pytest
    from _pytest.junitxml import mangle_test_address
    from defusedxml import ElementTree
    from defusedxml.common import DefusedXmlException

    if "::" not in nodeid or returncode not in {pytest.ExitCode.OK, pytest.ExitCode.TESTS_FAILED}:
        return "HARNESS_ERROR"
    try:
        root = ElementTree.parse(junit_report).getroot()
    except (OSError, ParseError, DefusedXmlException):
        return "HARNESS_ERROR"
    suites = root.findall("testsuite")
    if root.tag != "testsuites" or len(suites) != 1:
        return "HARNESS_ERROR"
    (suite,) = suites
    cases = suite.findall("testcase")
    if not cases or suite.get("errors") != "0" or root.find(".//error") is not None:
        return "HARNESS_ERROR"

    file = nodeid.partition("::")[0]
    *parents, selected_name = mangle_test_address(nodeid)
    classname = ".".join(parents)
    names: set[str] = set()
    for case in cases:
        name = case.get("name", "")
        selected = name == selected_name or (
            "[" not in selected_name and name.startswith(selected_name + "[") and name.endswith("]")
        )
        if (
            not selected
            or case.get("file") != file
            or case.get("classname") != classname
            or name in names
            or len(case.findall("failure") + case.findall("skipped")) > 1
        ):
            return "HARNESS_ERROR"
        names.add(name)
    failures = suite.findall("testcase/failure")
    skips = len(suite.findall("testcase/skipped"))
    if (
        suite.get("tests") != str(len(cases))
        or suite.get("failures") != str(len(failures))
        or suite.get("skipped") != str(skips)
        or skips != 0
        or (returncode == pytest.ExitCode.TESTS_FAILED) != bool(failures)
        or any(item.get("message", "").startswith("[XPASS(strict)]") for item in failures)
    ):
        return "HARNESS_ERROR"
    return "RED" if failures else "GREEN_MUTATION_SURVIVED"


def _run_n10_source_flip(
    repo_root: Path,
    case: _N10SourceFlipCase,
) -> dict[str, Any]:
    """Run one guarded source mutation and restore the exact original bytes."""

    source_path = repo_root / case.relative_path
    original = source_path.read_bytes()
    original_hash = hashlib.sha256(original).hexdigest()
    source_text = original.decode("utf-8")
    guard_count = source_text.count(case.old_source)
    if guard_count != 1:
        return {
            "mutation_id": case.mutation_id,
            "result": "HARNESS_ERROR",
            "proof": {"source_guard_count": guard_count},
        }
    line = source_text[: source_text.index(case.old_source)].count("\n") + 1
    completed: subprocess.CompletedProcess[str] | None = None
    harness_error: str | None = None
    outcome = "HARNESS_ERROR"
    started = time.monotonic()
    try:
        with TemporaryDirectory(prefix="n10-source-flip-") as temporary:
            junit_report = Path(temporary) / "probe.xml"
            source_path.write_text(
                source_text.replace(case.old_source, case.new_source, 1),
                encoding="utf-8",
            )
            completed = subprocess.run(
                (
                    sys.executable,
                    "-m",
                    "pytest",
                    case.probe_nodeid,
                    "-q",
                    "-o",
                    "junit_family=xunit1",
                    f"--junitxml={junit_report}",
                ),
                cwd=repo_root,
                env={
                    **os.environ,
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONPATH": f"{repo_root / 'src'}:{repo_root}",
                    "JAX_PLATFORMS": "cpu",
                },
                text=True,
                capture_output=True,
                timeout=600,
                check=False,
            )
            outcome = _source_flip_probe_outcome(
                completed.returncode, case.probe_nodeid, junit_report
            )
    except Exception as exc:  # pragma: no cover - emitted as harness evidence.
        harness_error = str(exc)
    finally:
        source_path.write_bytes(original)

    restored = source_path.read_bytes()
    restored_hash = hashlib.sha256(restored).hexdigest()
    if restored != original or restored_hash != original_hash:
        return {
            "mutation_id": case.mutation_id,
            "result": "HARNESS_ERROR",
            "proof": {
                "error": "source_restore_hash_mismatch",
                "before": original_hash,
                "after": restored_hash,
            },
        }
    if harness_error is not None or completed is None:
        return {
            "mutation_id": case.mutation_id,
            "result": "HARNESS_ERROR",
            "proof": harness_error or "source_flip_probe_not_run",
        }
    output = f"{completed.stdout}\n{completed.stderr}"
    signal_observed = case.expected_red_signal in output
    return {
        "mutation_id": case.mutation_id,
        "file": case.relative_path,
        "line": line,
        "result": "HARNESS_ERROR" if outcome == "RED" and not signal_observed else outcome,
        "proof": {
            "command": [str(item) for item in completed.args],
            "exit_code": completed.returncode,
            "expected_red_signal": case.expected_red_signal,
            "signal_observed": signal_observed,
            "selected_call_failure_observed": outcome == "RED",
            "source_restored_sha256": restored_hash,
            "wall_time_seconds": round(time.monotonic() - started, 6),
            "stdout_tail": "\n".join(completed.stdout.splitlines()[-20:]),
            "stderr_tail": "\n".join(completed.stderr.splitlines()[-20:]),
        },
    }


def run_source_flip_mutations(repo_root: Path) -> dict[str, Any]:
    """Run N10-local and canonical Stage-3 source mutations serially."""

    from tools.quality.validation import check_layer3_gy_composition_artifacts

    local_results = tuple(
        _run_n10_source_flip(repo_root, case) for case in _n10_source_flip_cases()
    )
    composition_results = check_layer3_gy_composition_artifacts.run_source_flip_mutations(repo_root)
    all_red = all(
        result.get("result") == "RED" for result in (*local_results, *composition_results)
    )
    return {
        "status": "pass" if all_red else "fail",
        "issues": [] if all_red else [{"code": "source_flip_mutation_survived"}],
        "local_results": list(local_results),
        "delegated_composition_results": list(composition_results),
    }


def _check_canonical(
    repo_root: Path,
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
    artifact_path: Path | None = None,
) -> dict[str, Any]:
    stability = check_provenance_stability(repo_root, source_context=source_context)
    if stability.get("status") != "stable":
        return {"status": "fail", "issues": stability.get("issues", [])}
    path = artifact_path or (repo_root / OUTPUT_PATH)
    if artifact_path is not None:
        path = _require_candidate_output_path(repo_root, path, source_context)
    if not path.is_file():
        return {
            "status": "fail",
            "issues": [{"code": "universality_contract_artifact_missing"}],
        }
    payload = _read_json(path)
    report = validate_payload(payload, source_context=source_context)
    if payload.get("proof_status") != "complete":
        report["issues"].append({"code": "proof_runs_pending"})
    report["issues"].extend(composition_depth_binding_issues(repo_root, payload))
    if report["issues"]:
        report["status"] = "fail"
    return report


def _rederive_audit(
    repo_root: Path,
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
    artifact_path: Path | None = None,
) -> dict[str, Any]:
    stability = check_provenance_stability(repo_root, source_context=source_context)
    if stability.get("status") != "stable":
        return {"status": "fail", "issues": stability.get("issues", [])}
    path = artifact_path or (repo_root / OUTPUT_PATH)
    if artifact_path is not None:
        path = _require_candidate_output_path(repo_root, path, source_context)
    if not path.is_file():
        return {
            "status": "fail",
            "issues": [{"code": "universality_contract_artifact_missing"}],
        }
    live, comparison_plan = _build_live_payload_with_plan(
        repo_root,
        lane="cached",
        source_context=source_context,
        source_artifact_path=path
        if source_context is not None and artifact_path is not None
        else None,
    )
    committed = _read_json(path)
    issues = list(validate_payload(committed, source_context=source_context)["issues"])
    try:
        live = _reconcile_artifact_records(committed, live, comparison_plan)
    except UniversalityContractError as exc:
        issues.append({"code": str(exc).partition(":")[0]})
    if committed != live:
        issues.append({"code": "universality_contract_rederive_drift"})
    return {"status": "pass" if not issues else "fail", "issues": issues}


def verify_current_depth_proof_candidate(
    repo_root: Path,
    *,
    candidate_artifact_path: Path,
    source_context: CandidateSubstrateSourceContext,
) -> CurrentDepthProofVerificationReport:
    """Replay current candidate evidence without asserting archival equivalence."""

    return _current_depth_candidate.verify_current_depth_proof_candidate(
        repo_root,
        candidate_artifact_path=candidate_artifact_path,
        source_context=source_context,
    )


def _main_report(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    root = args.repo_root.resolve()
    try:
        from tools.quality.validation.substrate_source_context import (
            candidate_source_context_for_entrypoint,
        )

        source_context = candidate_source_context_for_entrypoint(
            root,
            source_owner_root=args.source_owner_root,
            workspace_root=args.workspace_root,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        return {
            "status": "fail",
            "issues": [{"code": str(exc).partition(":")[0], "error": str(exc)}],
        }, 1
    output_path = args.output
    if output_path is not None and not output_path.is_absolute():
        output_base = source_context.workspace_root if source_context is not None else Path.cwd()
        output_path = output_base / output_path
    if args.corrupt_field_drift_check:
        report = corrupt_field_drift_check(
            root, source_context=source_context, artifact_path=output_path
        )
        return report, 1 if report["status"] == "fail" else 0
    if args.source_flip_mutations:
        if source_context is not None:
            return {
                "status": "fail",
                "issues": [{"code": "source_context_not_supported_for_source_flip"}],
            }, 1
        report = run_source_flip_mutations(root)
        return report, 0 if report["status"] == "pass" else 1
    if args.rederive_audit:
        report = _rederive_audit(root, source_context=source_context, artifact_path=output_path)
        return report, 0 if report["status"] == "pass" else 1
    if args.characterize_compiler:
        if source_context is not None:
            return {
                "status": "fail",
                "issues": [{"code": "source_context_not_supported_for_characterization"}],
            }, 1
        with _temporary_environment(
            {
                "POLISYOS_LLM_GATEWAY_TIMEOUT_S": "600",
                "POLISYOS_LLM_GATEWAY_MAX_RETRIES": "1",
                "POLISYOS_LLM_CACHE_TTL_S": "0",
                "POLISYOS_LLM_CACHE_MAXSIZE": "0",
            }
        ):
            report = asyncio.run(_characterize_compiler_conformance(root))
        return report, 0 if report["status"] == "pass" else 1
    if args.characterize_compiler_capabilities:
        if source_context is not None:
            return {
                "status": "fail",
                "issues": [{"code": "source_context_not_supported_for_characterization"}],
            }, 1
        with _temporary_environment(
            {
                "POLISYOS_LLM_GATEWAY_TIMEOUT_S": "600",
                "POLISYOS_LLM_GATEWAY_MAX_RETRIES": "1",
                "POLISYOS_LLM_CACHE_TTL_S": "0",
                "POLISYOS_LLM_CACHE_MAXSIZE": "0",
            }
        ):
            report = asyncio.run(_characterize_structured_compiler_capabilities(root))
        return report, 0 if report["status"] == "pass" else 1
    if args.characterize_compiler_structured:
        if source_context is not None:
            return {
                "status": "fail",
                "issues": [{"code": "source_context_not_supported_for_characterization"}],
            }, 1
        with _temporary_environment(
            {
                "POLISYOS_LLM_GATEWAY_TIMEOUT_S": "600",
                "POLISYOS_LLM_GATEWAY_MAX_RETRIES": "1",
                "POLISYOS_LLM_CACHE_TTL_S": "0",
                "POLISYOS_LLM_CACHE_MAXSIZE": "0",
            }
        ):
            report = asyncio.run(_characterize_structured_compiler_conformance(root))
        return report, 0 if report["status"] == "pass" else 1
    if args.capture_proof_runs:
        try:
            data = capture_and_write_payload(
                root,
                source_context=source_context,
                output_path=output_path,
                compiler_model_plan=args.compiler_model_plan,
            )
        except (UniversalityContractError, ValueError) as exc:
            return {
                "status": "fail",
                "issues": [{"code": str(exc).partition(":")[0], "error": str(exc)}],
            }, 1
        payload = json.loads(data)
        return {
            "status": "pass",
            "issues": [],
            "contract_content_hash": payload["contract_content_hash"],
            "domain_terminals": {
                role: run["terminal_distribution"] for role, run in payload["domain_runs"].items()
            },
        }, 0
    if args.write:
        if source_context is not None and output_path is None:
            return {"status": "fail", "issues": [{"code": "candidate_output_target_required"}]}, 1
        stability = check_provenance_stability(root, source_context=source_context)
        if stability.get("status") != "stable":
            return {"status": "fail", "issues": stability.get("issues", [])}, 1
        try:
            target = output_path if output_path is not None else root / OUTPUT_PATH
            data = write_payload(root, target, source_context=source_context)
        except (UniversalityContractError, ValueError) as exc:
            return {
                "status": "fail",
                "issues": [{"code": str(exc).partition(":")[0], "error": str(exc)}],
            }, 1
        payload = json.loads(data)
        return {
            "status": "pass",
            "issues": [],
            "contract_content_hash": payload["contract_content_hash"],
        }, 0
    report = _check_canonical(root, source_context=source_context, artifact_path=output_path)
    return report, 0 if report["status"] == "pass" else 1


def main(argv: Sequence[str] | None = None) -> int:
    """Run one universality validator mode after the mandatory preflight."""

    started = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true")
    modes.add_argument("--corrupt-field-drift-check", action="store_true")
    modes.add_argument("--rederive-audit", action="store_true")
    modes.add_argument("--source-flip-mutations", action="store_true")
    modes.add_argument("--characterize-compiler", action="store_true")
    modes.add_argument("--characterize-compiler-capabilities", action="store_true")
    modes.add_argument("--characterize-compiler-structured", action="store_true")
    modes.add_argument("--capture-proof-runs", action="store_true")
    modes.add_argument("--write", action="store_true")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--source-owner-root", type=Path)
    parser.add_argument("--workspace-root", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--compiler-model", action="append", dest="compiler_model_plan")
    parser.add_argument("--output-format", choices=("text", "json"), default="text")
    args = parse_args_for_timing(
        parser,
        argv,
        mode_options=(
            "--capture-proof-runs",
            "--characterize-compiler",
            "--characterize-compiler-capabilities",
            "--characterize-compiler-structured",
            "--check",
            "--corrupt-field-drift-check",
            "--rederive-audit",
            "--source-flip-mutations",
            "--write",
        ),
    )
    # Recomputing owners may emit diagnostics through sinks bound before Python-level
    # redirection, or through descendants. Keep one structural emission boundary so
    # the validator always owns exactly one machine-readable output document.
    with _suppress_non_contract_process_output():
        report, exit_code = _main_report(args)
    report["wall_time_seconds"] = round(max(0.0, time.monotonic() - started), 6)
    if args.output_format == "json":
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(json.dumps(report, sort_keys=True))
    return exit_code


def _dirty_upstream_paths(repo_root: Path) -> list[str]:
    result = subprocess.run(
        ["git", "status", "--porcelain=v1", "--", *_UPSTREAM_PATHS],
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise UniversalityContractError("upstream_dirty_census_failed:" + result.stderr.strip())
    return sorted(line[3:].strip() for line in result.stdout.splitlines() if line.strip())


def _extend_owner_issues(
    target: list[dict[str, Any]],
    owner: str,
    owner_issues: object,
) -> None:
    for issue in owner_issues or ():
        if isinstance(issue, Mapping):
            target.append(
                {
                    "code": f"{owner}_owner_validation_failed",
                    "owner_issue": dict(issue),
                }
            )
        else:
            target.append({"code": f"{owner}_owner_validation_failed", "owner_issue": issue})


def composition_depth_binding_issues(
    repo_root: Path, payload: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Compare recorded depth evidence with the selected composition owner output.

    New records compare the checked candidate projection of the selected run
    and receipts. Legacy records require the original exact run and receipts.
    Neither equality grants simulation, deployment, or promotion authority.

    Args:
        repo_root: Root containing the selected composition output.
        payload: Depth capstone whose recorded source and evidence are checked.

    Returns:
        Source-selection or evidence-drift issues, empty on a match.
    """
    from polisyos.runtime.quality.recursive_generation_cycle import (
        _is_authenticated_legacy_v1,
    )

    depth = _mapping(payload.get("depth_evidence"))
    legacy = "comparison_rule_version" not in depth
    try:
        composition = _read_json(repo_root / COMPOSITION_PATH)
        expected = (
            _legacy_composition_depth_evidence(composition)
            if legacy
            else _composition_depth_evidence(composition)
        )
        if (
            _mapping(payload.get("source_refs")).get("composition_contract") != COMPOSITION_PATH
            or _canonical_json(depth) != _canonical_json(expected)
            or _canonical_json(payload.get("gy_g_strangle_receipt"))
            != _canonical_json(composition.get("depth_n_strangle_receipt"))
        ):
            return [
                {
                    "code": "universality_composition_depth_evidence_drift",
                    "source_path": COMPOSITION_PATH,
                }
            ]
        if legacy:
            (run,) = composition["recursive_runs"]
            if _is_authenticated_legacy_v1(run):
                # Exact historical run identity establishes the recorded history.
                # Those runs precede the selected CAS inputs needed for replay.
                return [
                    {
                        "code": "universality_historical_composition_replay_not_established",
                        "source_path": COMPOSITION_PATH,
                    }
                ]
            _checked_depth_composition_payload(composition)
    except (OSError, KeyError, TypeError, ValueError, UniversalityContractError) as exc:
        return [
            {
                "code": "universality_composition_depth_evidence_unavailable",
                "source_path": COMPOSITION_PATH,
                "error": str(exc),
            }
        ]
    return []


def _checked_depth_composition_payload(composition: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the complete selected composition run before comparing it."""
    from tools.quality.validation.check_layer3_gy_composition_artifacts import (
        _checked_comparison_payload,
    )

    runs = composition.get("recursive_runs")
    if not isinstance(runs, list) or len(runs) != 1 or not isinstance(runs[0], Mapping):
        raise UniversalityContractError("composition_recursive_run_population_invalid")
    # The owner checks the original typed run, its N5 receipt and the embedded
    # result's exact CAS address before projecting emission-specific records.
    source_issues: list[dict[str, str]] = []
    comparison = _checked_comparison_payload(
        dict(composition), source_issues, path=COMPOSITION_PATH
    )
    if comparison is None:
        codes = ",".join(sorted({issue["code"] for issue in source_issues}))
        raise UniversalityContractError(f"composition_depth_source_invalid:{codes}")
    return comparison


def _composition_depth_evidence(composition: Mapping[str, Any]) -> dict[str, Any]:
    """Derive stable diagnostic identities from the checked composition run."""
    comparison = _checked_depth_composition_payload(composition)
    (recorded_run,) = composition["recursive_runs"]
    (run,) = comparison["recursive_runs"]
    receipts = comparison["composition_receipts"]
    diagnostics = []
    for recorded, projected in zip(recorded_run["nodes"], run["nodes"], strict=True):
        result = recorded["joint_simulation"]
        if result is None:
            continue
        # The projection bytes are opaque here. The displayed facts come from
        # the corresponding typed receipt validated by the composition owner.
        result_digest = hashlib.sha256(projected["joint_simulation"].encode("utf-8"))
        diagnostics.append(
            {
                "node_ref": recorded["node_ref"],
                "result_comparison_content_hash": f"sha256:{result_digest.hexdigest()}",
                "uncertainty_kind": result["receipt"]["uncertainty_kind"],
                "interaction_term_count": len(result["interaction_terms"]),
            }
        )
    return {
        "comparison_rule_version": _COMPOSITION_DEPTH_COMPARISON_RULE,
        "authority_scope": run["authority_scope"],
        "controller_ref": run["controller_ref"],
        "observed_max_depth": run["observed_max_depth"],
        "recursive_graph_ref": run["recursive_graph_ref"],
        "recursive_graph_content_hash": run["recursive_graph_content_hash"],
        "comparison_content_hash": gy_recorded_content_hash(
            {"recursive_run": run, "composition_receipts": receipts}
        ),
        "joint_simulation_diagnostics": diagnostics,
        "composition_receipts": [
            {"receipt_id": item["receipt_id"], "receipt_ref": item["receipt_ref"]}
            for item in receipts
        ],
    }


def _legacy_composition_depth_evidence(composition: Mapping[str, Any]) -> dict[str, Any]:
    """Project the exact emission identities recorded by earlier capstones."""
    runs = composition.get("recursive_runs")
    if not isinstance(runs, list) or len(runs) != 1 or not isinstance(runs[0], Mapping):
        raise UniversalityContractError("composition_recursive_run_population_invalid")
    (run,) = runs
    return {
        "authority_scope": run.get("authority_scope"),
        "controller_ref": run.get("controller_ref"),
        "observed_max_depth": run.get("observed_max_depth"),
        "recursive_run_content_hash": run.get("content_hash"),
        "recursive_graph_ref": run.get("recursive_graph_ref"),
        "recursive_graph_content_hash": run.get("recursive_graph_content_hash"),
        "joint_simulation_receipts": _joint_simulation_receipts(run),
        "composition_receipts": [
            {"receipt_id": item.get("receipt_id"), "receipt_ref": item.get("receipt_ref")}
            for item in _mappings(composition.get("composition_receipts"))
        ],
    }


def _joint_simulation_receipts(recursive_run: Mapping[str, Any]) -> list[dict[str, Any]]:
    receipts: list[dict[str, Any]] = []
    for node in _mappings(recursive_run.get("nodes")):
        simulation = _mapping(node.get("joint_simulation"))
        receipt = _mapping(simulation.get("receipt"))
        if not receipt:
            continue
        receipts.append(
            {
                "node_ref": node.get("node_ref"),
                "receipt_id": receipt.get("receipt_id"),
                "payload_hash": receipt.get("payload_hash"),
                "uncertainty_kind": receipt.get("uncertainty_kind"),
                "interaction_term_count": len(simulation.get("interaction_terms") or []),
            }
        )
    return receipts


def _contract_content_hash(payload: Mapping[str, Any]) -> str:
    stable = dict(payload)
    stable.pop("contract_content_hash", None)
    return gy_content_hash(stable)


def _reissue_artifact_recording_envelopes_after_comparison_migration(
    frozen: Mapping[str, Any],
    reconciled: Mapping[str, Any],
    comparison_plan: GyComparisonProjectionPlan,
) -> dict[str, Any]:
    """Rebind sibling route and authority envelopes after root migration."""

    migrated = copy.deepcopy(dict(reconciled))
    frozen_recordings = _mapping(frozen.get("proof_recordings"))
    reconciled_recordings = _mapping(migrated.get("proof_recordings"))
    reconciled_routes = _mapping(migrated.get("domain_runs"))
    recording_pointers = {
        str(row.get("json_pointer"))
        for row in comparison_plan.manifest
        if row.get("owner_rule") == _DEPTH_CONTROLLED_RECORDING_COMPARISON_RULE
    }
    for role in PLAIN_LANGUAGE_PROOF_REQUESTS:
        pointer = f"/proof_recordings/{role}"
        if pointer not in recording_pointers:
            continue
        prior_recording = _mapping(frozen_recordings.get(role))
        current_recording = _mapping(reconciled_recordings.get(role))
        if current_recording == prior_recording:
            continue
        prior_admission = _mapping(prior_recording.get("authority_source_admission"))
        if not prior_admission:
            raise UniversalityContractError(
                "comparison_migration_prior_authority_admission_missing"
            )
        current_route = _mapping(reconciled_routes.get(role))
        if not current_route:
            raise UniversalityContractError("comparison_migration_replayed_domain_run_missing")
        rebound_recording, rebound_route = (
            _reissue_authority_source_envelopes_after_comparison_migration(
                current_recording,
                prior_admission=prior_admission,
                prior_migration_receipt=_mapping(
                    prior_recording.get("authority_source_migration_receipt")
                ),
                replayed_domain_run=current_route,
                expected_role=role,
            )
        )
        reconciled_recordings[role] = rebound_recording
        reconciled_routes[role] = rebound_route
    migrated["proof_recordings"] = reconciled_recordings
    migrated["domain_runs"] = reconciled_routes
    return migrated


def _reconcile_artifact_records(
    frozen: Mapping[str, Any],
    live: Mapping[str, Any],
    comparison_plan: GyComparisonProjectionPlan,
) -> dict[str, Any]:
    if frozen.get("contract_content_hash") != _contract_content_hash(frozen):
        raise UniversalityContractError("universality_legacy_contract_content_hash_drift")
    if frozen.get("comparison_admission_manifest") not in (
        None,
        comparison_plan.manifest,
    ):
        raise UniversalityContractError("universality_comparison_admission_manifest_drift")
    identity_fields = _COMPARISON_IDENTITY_FIELDS | {"contract_content_hash"}
    frozen_body = {key: value for key, value in frozen.items() if key not in identity_fields}
    live_body = {key: value for key, value in live.items() if key not in identity_fields}
    try:
        reconciled = comparison_plan.preserve_admitted_blocks(frozen_body, live_body)
    except ValueError as exc:
        raise UniversalityContractError(str(exc)) from exc
    if not isinstance(reconciled, dict):  # pragma: no cover - mapping inputs
        raise UniversalityContractError("universality_contract_comparison_projection_invalid")
    reconciled = _reissue_artifact_recording_envelopes_after_comparison_migration(
        frozen_body,
        reconciled,
        comparison_plan,
    )
    _set_artifact_identities(reconciled, comparison_plan)
    return reconciled


def _comparison_content_hash(
    payload: Mapping[str, Any],
    plan: GyComparisonProjectionPlan,
) -> str:
    stable = {
        str(key): value
        for key, value in payload.items()
        if key != "contract_content_hash" and key not in _COMPARISON_IDENTITY_FIELDS
    }
    return gy_comparison_content_hash(
        stable,
        comparison_plan=plan,
    )


def _set_artifact_identities(
    payload: dict[str, Any],
    plan: GyComparisonProjectionPlan,
) -> None:
    payload["comparison_admission_manifest"] = plan.manifest
    payload["comparison_projection_schema_version"] = GY_COMPARISON_PROJECTION_SCHEMA_VERSION
    payload["comparison_rule_version"] = GY_VERIFICATION_COMPARISON_RULE_VERSION
    payload["comparison_content_hash"] = _comparison_content_hash(payload, plan)
    payload["contract_content_hash"] = _contract_content_hash(payload)


def _comparison_identity_issues(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    if (
        payload.get("comparison_projection_schema_version")
        != GY_COMPARISON_PROJECTION_SCHEMA_VERSION
    ):
        issues.append({"code": "comparison_projection_schema_version_invalid"})
    if payload.get("comparison_rule_version") != GY_VERIFICATION_COMPARISON_RULE_VERSION:
        issues.append({"code": "comparison_rule_version_invalid"})
    try:
        plan = _depth_plan_from_manifest(payload)
    except ValueError as exc:
        issues.append({"code": "comparison_admission_manifest_invalid", "error": str(exc)})
    else:
        if payload.get("comparison_content_hash") != _comparison_content_hash(payload, plan):
            issues.append({"code": "comparison_content_hash_drift"})
    return issues


def _depth_plan_from_manifest(
    payload: Mapping[str, Any],
) -> GyComparisonProjectionPlan:
    manifest = payload.get("comparison_admission_manifest")
    if manifest == [] and payload.get("proof_status") == "proof_runs_pending":
        return GyComparisonProjectionPlan(entries=())
    return build_gy_comparison_projection_plan_from_manifest(
        payload,
        manifest=manifest,
        owner_rule_registry={
            **canonical_promotion_verification_comparison_owner_rule_registry(),
            _DEPTH_CONTROLLED_RECORDING_COMPARISON_HISTORY_RULE: (
                _DEPTH_CONTROLLED_RECORDING_COMPARISON_HISTORY_OWNER_RULE
            ),
            _DEPTH_CONTROLLED_RECORDING_COMPARISON_RULE: (
                _DEPTH_CONTROLLED_RECORDING_COMPARISON_OWNER_RULE
            ),
            _DEPTH_PROMOTION_SUMMARY_COMPARISON_RULE: (
                _DEPTH_PROMOTION_SUMMARY_COMPARISON_OWNER_RULE
            ),
        },
    )


def _volatile_content_paths(value: object, path: str = "$") -> list[str]:
    paths: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            child_path = f"{path}.{key}"
            if is_gy_content_hash_excluded_field(str(key)):
                paths.append(child_path)
                continue
            paths.extend(_volatile_content_paths(item, child_path))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            paths.extend(_volatile_content_paths(item, f"{path}[{index}]"))
    return paths


def _mutate_volatile_values(value: object, path: str = "$") -> None:
    """Perturb operational clocks so the hash gate proves they are excluded."""

    if isinstance(value, dict):
        for key, item in value.items():
            if is_gy_content_hash_excluded_field(str(key)):
                value[key] = "gy-n10-operational-clock-mutation"
            else:
                _mutate_volatile_values(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _mutate_volatile_values(item, f"{path}[{index}]")


def _values_for_key(value: object, target_key: str) -> list[str]:
    values: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            if key == target_key and isinstance(item, str):
                values.append(item)
            values.extend(_values_for_key(item, target_key))
    elif isinstance(value, list):
        for item in value:
            values.extend(_values_for_key(item, target_key))
    return values


def _read_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise UniversalityContractError(f"json_object_required:{path.name}")
    return payload


def _file_sha256(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _semantic_hash(value: object) -> str:
    """Hash semantic content through the canonical clock-excluding owner."""

    from polisyos.pdc import gy_content_hash

    return gy_content_hash(value)


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def _mapping(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _mappings(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [dict(item) for item in value if isinstance(item, Mapping)]


def _strings(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value]


if __name__ == "__main__":
    import sys

    raise SystemExit(
        run_timed_entrypoint(
            main,
            script_path=__file__,
            argv=sys.argv[1:],
            started_perf_counter=_TIMING_STARTED_AT,
        )
    )
