"""Tests for safe structured diagnostics on terminal formalizer conflicts."""

from __future__ import annotations

import json

from polisyos.runtime.quality.design_generation import (
    ModelProfilePreflight,
    _formalizer_schema_failure_details,
    _terminal_result,
)
from polisyos.scientist.agent.formalizer import FormalizerSchemaValidationError


def test_formalizer_schema_failure_details_keep_phase_path_and_error_code() -> None:
    failure = FormalizerSchemaValidationError(
        "private raw response: model said to change duration",
        phase="draft_interventions",
        field_errors=[
            {
                "path": "policy_spec.interventions[0].params.duration_months",
                "error": "draft_conflict",
            },
            {"path": "TrinityBundle", "error": "raw model output: hidden value"},
        ],
        draft_id="private-draft-id",
    )

    details = _formalizer_schema_failure_details(failure)

    assert details == {
        "failure_code": "llm_formalizer_schema_validation_failed",
        "failure_phase": "draft_interventions",
        "field_errors": [
            {
                "path": "policy_spec.interventions[0].params.duration_months",
                "error": "draft_conflict",
            },
            {"path": "TrinityBundle", "error": "validation_failed"},
        ],
    }
    encoded = json.dumps(details, sort_keys=True)
    assert "private raw response" not in encoded
    assert "hidden value" not in encoded
    assert "private-draft-id" not in encoded


def test_terminal_result_preserves_safe_formalizer_details_and_legacy_reason() -> None:
    failure = FormalizerSchemaValidationError(
        "internal schema validation message",
        phase="draft_interventions",
        field_errors=[
            {
                "path": "policy_spec.interventions[0].params.duration_months",
                "error": "draft_conflict",
            }
        ],
    )
    details = _formalizer_schema_failure_details(failure)

    result = _terminal_result(
        design_problem_ref="sha256:" + "a" * 64,
        model_id="unit-model",
        preflight=ModelProfilePreflight(status="supported", model_id="unit-model"),
        status="generation_unavailable",
        reason="formalizer_call_failed:FormalizerSchemaValidationError",
        organ="formalizer",
        min_diverse_candidates=3,
        details=details,
    )

    assert result.status == "generation_unavailable"
    assert len(result.degraded_artifacts) == 1
    artifact = result.degraded_artifacts[0]
    assert artifact.organ == "formalizer"
    assert artifact.reason == "formalizer_call_failed:FormalizerSchemaValidationError"
    assert artifact.details == details
    assert result.candidates == ()


def test_terminal_diagnostic_rejects_raw_keys_even_when_they_look_like_codes() -> None:
    failure = FormalizerSchemaValidationError(
        "not public",
        phase="private_case_name",
        field_errors=[
            {"path": "policy_spec.interventions.0.private_case_name", "error": "unresolved_field"},
            {"path": "interventions[7].params.private_case_name", "error": "private_case_name"},
            {"path": "private_case_name", "error": "draft_conflict"},
            {"path": "model response with prose", "error": "draft_conflict"},
        ],
    )
    details = _formalizer_schema_failure_details(failure)
    assert details["failure_phase"] == "schema_validation"
    assert details["field_errors"] == [
        {"path": "policy_spec.interventions[0]", "error": "unresolved_field"},
        {"path": "interventions[7].params", "error": "validation_failed"},
    ]
    assert "private_case_name" not in json.dumps(details)
