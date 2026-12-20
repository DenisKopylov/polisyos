"""Compiler characterization probe matrices and structured response classification."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

_BASE_COMPILER_CHARACTERIZATION_MATRIX = tuple(
    {
        "probe_id": (
            f"{family}-{budget}"
            if prompt_variant == "generic_collection_invariant_v1"
            else f"source-nonstrengthening-{family}-{budget}"
        ),
        "model_id": model_id,
        "prompt_variant": prompt_variant,
        "request_parameters": {
            "max_tokens": budget,
            **({"reasoning_split": True} if reasoning_split else {}),
        },
    }
    for prompt_variant in (
        "generic_collection_invariant_v1",
        "source_semantics_non_strengthening_v1",
    )
    for family, model_id, reasoning_split in (
        ("kimi-forced-tool", "moonshotai/Kimi-K2.6", False),
        ("minimax-forced-tool", "MiniMaxAI/MiniMax-M2.7", False),
        ("minimax-reasoning-split", "MiniMaxAI/MiniMax-M2.7", True),
    )
    for budget in (8192, 16384, 32768)
)
COMPILER_CHARACTERIZATION_MATRIX = _BASE_COMPILER_CHARACTERIZATION_MATRIX + tuple(
    {
        "probe_id": f"optional-complete-kimi-seed-{seed}",
        "model_id": "moonshotai/Kimi-K2.6",
        "prompt_variant": "optional_structure_completeness_v1",
        "request_parameters": {"max_tokens": 8192, "seed": seed},
        "confirmation_repetitions": 2,
    }
    for seed in (0, 1, 42)
)
_SUPERSEDED_CHARACTERIZATION_PROBE_IDS = frozenset(
    {
        "source-nonstrengthening-kimi-forced-tool-8192",
        "source-nonstrengthening-kimi-forced-tool-16384",
        "source-nonstrengthening-kimi-forced-tool-32768",
    }
)
STRUCTURED_CAPABILITY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "probe": {"type": "string", "enum": ["policyos"]},
        "time_semantics": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "frequency": {"type": "string", "enum": ["M", "Q", "Y"]},
                "start_date": {"type": "string"},
                "step_count": {"type": "integer", "minimum": 1},
                "end_date": {"type": "string", "minLength": 1},
            },
            "required": ["frequency", "start_date"],
            "anyOf": [
                {"required": ["step_count"]},
                {"required": ["end_date"]},
            ],
        },
    },
    "required": ["probe", "time_semantics"],
}
_STRUCTURED_CAPABILITY_MODES = (
    "loose_tool",
    "strict_tool",
    "response_format_json_schema",
    "response_format_json_schema_with_tool",
    "structured_outputs_json_with_tool",
)
STRUCTURED_COMPILER_CAPABILITY_MATRIX = tuple(
    {
        "probe_id": f"{model_slug}-{mode}",
        "model_id": model_id,
        "mode": mode,
    }
    for model_slug, model_id in (
        ("kimi", "moonshotai/Kimi-K2.6"),
        ("minimax", "MiniMaxAI/MiniMax-M2.7"),
    )
    for mode in _STRUCTURED_CAPABILITY_MODES
)


def _structured_capability_payload_valid(payload: object) -> bool:
    """Validate a probe payload against the exact request schema."""

    if not isinstance(payload, Mapping) or set(payload) != {
        "probe",
        "time_semantics",
    }:
        return False
    if payload.get("probe") != "policyos":
        return False
    time_semantics = payload.get("time_semantics")
    if not isinstance(time_semantics, Mapping):
        return False
    if not set(time_semantics).issubset({"frequency", "start_date", "step_count", "end_date"}):
        return False
    if time_semantics.get("frequency") not in {"M", "Q", "Y"}:
        return False
    if not isinstance(time_semantics.get("start_date"), str):
        return False
    step_count = time_semantics.get("step_count")
    end_date = time_semantics.get("end_date")
    valid_step = (
        isinstance(step_count, int) and not isinstance(step_count, bool) and step_count >= 1
    )
    valid_end = isinstance(end_date, str) and bool(end_date)
    return valid_step or valid_end


def _classify_structured_capability_response(response: object) -> dict[str, Any]:
    """Classify constrained output without promoting content into a tool call."""

    raw = getattr(response, "raw", None)
    degraded_reasons: list[str] = []
    if isinstance(raw, Mapping):
        events = raw.get("_gateway_degraded_events")
        if isinstance(events, list):
            degraded_reasons = [
                str(event.get("reason"))
                for event in events
                if isinstance(event, Mapping) and event.get("reason")
            ]
    tool_calls = list(getattr(response, "tool_calls", None) or [])
    carrier_kind = "missing"
    constraint_status = "carrier_missing"
    if tool_calls:
        carrier_kind = "tool_arguments"
        matching = [
            call for call in tool_calls if getattr(call, "name", "") == "emit_conformance_probe"
        ]
        valid = (
            len(matching) == 1
            and getattr(matching[0], "error_envelope", None) is None
            and _structured_capability_payload_valid(getattr(matching[0], "arguments", None))
        )
        constraint_status = "pass" if valid else "schema_invalid"
    else:
        content = str(getattr(response, "content", "") or "")
        if content.strip():
            carrier_kind = "assistant_content"
            try:
                payload = json.loads(content)
            except json.JSONDecodeError:
                constraint_status = "json_invalid"
            else:
                constraint_status = (
                    "pass" if _structured_capability_payload_valid(payload) else "schema_invalid"
                )
    if degraded_reasons:
        constraint_status = "response_format_degraded"
    return {
        "carrier_kind": carrier_kind,
        "constraint_status": constraint_status,
        "usable_for_compiler": (
            carrier_kind == "tool_arguments"
            and constraint_status == "pass"
            and not degraded_reasons
        ),
        "degraded_reasons": degraded_reasons,
    }


def _structured_conformance_probe_id(
    *,
    mode: str,
    role: str,
    seed: int,
    repetition: int,
) -> str:
    mode_slug = mode.replace("_", "-")
    return f"structured-{mode_slug}-{role}-seed-{seed}-r{repetition}"
