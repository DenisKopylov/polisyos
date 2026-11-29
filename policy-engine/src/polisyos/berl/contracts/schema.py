"""Schema helpers for BERL ExplanationBundle artifacts."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING

from pydantic import JsonValue, TypeAdapter

from polisyos.berl.contracts.explanation_bundle import (
    EXPLANATION_BUNDLE_SCHEMA_VERSION,
    ExplanationBundle,
    bundle_json_schema,
)

if TYPE_CHECKING:
    from pathlib import Path


_PERSISTED_REQUIRED_FIELDS = (
    "schema_version",
    "bundle_id",
    "created_at",
    "model",
    "prediction",
    "feature_context",
    "assumptions",
    "methods",
    "validity",
    "audit",
)
_JSON_VALUE: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)
# Pydantic also accepts non-RFC3339 datetime spellings in the strict JSON path.
_WIRE_DATE_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def parse_persisted_explanation_bundle_payload(payload: object) -> ExplanationBundle:
    """Parse a decoded JSON object under the persisted bundle contract.

    Args:
        payload: Decoded JSON supplied by the selected loader or persisted validator.

    Returns:
        An admitted wire bundle. Display eligibility is independently evaluated.

    Raises:
        ValueError: If the version, required fields, or wire values are invalid.
    """
    if not isinstance(payload, Mapping):
        raise ValueError("explanation_bundle_persisted_payload_invalid")
    if any(field_name not in payload for field_name in _PERSISTED_REQUIRED_FIELDS):
        raise ValueError("explanation_bundle_persisted_field_missing")
    if payload.get("schema_version") != EXPLANATION_BUNDLE_SCHEMA_VERSION:
        raise ValueError("explanation_bundle_manifest_contract_mismatch")

    created_at = payload.get("created_at")
    if not isinstance(created_at, str) or _WIRE_DATE_TIME.fullmatch(created_at) is None:
        raise ValueError("explanation_bundle_persisted_payload_invalid")

    try:
        json_payload = _JSON_VALUE.validate_python(dict(payload), strict=True)
        return ExplanationBundle.model_validate_json(
            json.dumps(json_payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
            strict=True,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("explanation_bundle_persisted_payload_invalid") from exc


def explanation_bundle_schema_id() -> str:
    """Return the stable schema id for the current bundle version."""

    return (
        "https://polisyos.local/schemas/berl/explanation_bundle/"
        f"{EXPLANATION_BUNDLE_SCHEMA_VERSION}"
    )


def generated_explanation_bundle_schema() -> dict[str, object]:
    """Return the reproducible persisted-output profile for ExplanationBundle."""

    schema = bundle_json_schema()
    schema["$id"] = explanation_bundle_schema_id()
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["title"] = "BERL ExplanationBundle"
    schema["description"] = (
        "Versioned audit contract for bounded, assumption-scoped model explanations."
    )
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        raise TypeError("ExplanationBundle schema must define object properties")
    properties["schema_version"] = {"const": EXPLANATION_BUNDLE_SCHEMA_VERSION}
    schema["required"] = list(_PERSISTED_REQUIRED_FIELDS)
    return schema


def write_explanation_bundle_schema(path: Path) -> None:
    """Write the generated schema to a JSON file."""

    payload = json.dumps(generated_explanation_bundle_schema(), indent=2, sort_keys=True)
    path.write_text(payload + "\n", encoding="utf-8")
