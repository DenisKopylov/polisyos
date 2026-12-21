from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest
from pydantic import ValidationError

from polisyos.core.contracts.runtime import (
    RunCandidateBlockedAcquisitionHistoryEntryV1,
    RunCandidateSimulationProjection,
)

_SCHEMA_VERSION = "policyos.runtime.run_candidate_blocked_acquisition_history.v1"
_REF_KINDS = {
    "route_receipt_ref": "runtime_quality.acquisition_route_loop_receipt",
    "reentry_receipt_ref": "runtime_quality.acquisition_overlay_reentry_receipt",
    "evaluation_decision_ref": "runtime_quality.acquisition_evaluation_decision",
    "selected_basis_ref": "runtime_quality.acquisition_evaluation_basis",
    "previous_n4_source_ref": "runtime.quality.n4_candidate_scenario_source",
    "new_candidate_source_ref": "runtime.quality.n4_candidate_scenario_source",
    "origin_source_ref": "runtime.quality.n4_candidate_scenario_source",
    "expected_origin_source_ref": "runtime.quality.n4_candidate_scenario_source",
}


def _ref(kind: str, digit: str) -> dict[str, str]:
    return {
        "artifact_id": f"sha256:{digit * 64}",
        "kind": kind,
        "media_type": "application/json",
        "manifest_profile_sha256": "sha256:" + "f" * 64,
    }


def _wire_row() -> dict[str, Any]:
    refs = {
        field_name: _ref(kind, digit)
        for (field_name, kind), digit in zip(_REF_KINDS.items(), "12345678", strict=True)
    }
    refs["expected_origin_source_ref"] = deepcopy(refs["origin_source_ref"])
    return {
        "schema_version": _SCHEMA_VERSION,
        "source_job_id": "source-job-1",
        "action_job_id": "action-job-2",
        "candidate_id": "candidate-new",
        "route_id": "sha256:" + "9" * 64,
        "action_generation": 3,
        **refs,
        "source_cycle_index": 4,
        "continued_cycle_index": 5,
    }


def test_candidate_blocked_history_schema_requires_exact_selected_json_refs() -> None:
    schema = RunCandidateBlockedAcquisitionHistoryEntryV1.model_json_schema()
    for field_name, kind in _REF_KINDS.items():
        ref_schema = schema["properties"][field_name]
        assert field_name in schema["required"]
        assert "anyOf" not in ref_schema
        assert ref_schema["required"] == [
            "artifact_id",
            "kind",
            "media_type",
            "manifest_profile_sha256",
        ]
        assert ref_schema["properties"] == {
            "kind": {"const": kind},
            "media_type": {"const": "application/json"},
            "manifest_profile_sha256": {
                "type": "string",
                "pattern": "^sha256:[0-9a-f]{64}$",
            },
        }


def test_candidate_blocked_history_round_trips_through_candidate_projection() -> None:
    row = RunCandidateBlockedAcquisitionHistoryEntryV1.model_validate(_wire_row())
    restored_row = RunCandidateBlockedAcquisitionHistoryEntryV1.model_validate_json(
        row.model_dump_json()
    )
    assert restored_row == row
    assert restored_row.terminal_outcome == "reentry_completed"
    assert restored_row.simulation_status == "simulation_blocked"
    assert restored_row.scheduler_action == "defer"
    assert restored_row.blocker_code == "budget_exhausted_for_next_level"
    assert restored_row.numerical_result_status == "not_established"
    assert restored_row.currentness_status == "not_established"
    assert restored_row.authority_purpose == "candidate_observation_only"
    assert restored_row.publication_authority is False

    projection = RunCandidateSimulationProjection.model_validate(
        {
            "run_id": "candidate-run",
            "artifact_status": "resolved",
            "source_ref": _ref("runtime.compiled_recursive_generation_cycle", "a"),
            "source_content_hash": "sha256:" + "a" * 64,
            "acquisition_history": [row.model_dump(mode="json")],
        }
    )
    restored_projection = RunCandidateSimulationProjection.model_validate_json(
        projection.model_dump_json()
    )
    selected = restored_projection.acquisition_history[0]
    assert type(selected) is RunCandidateBlockedAcquisitionHistoryEntryV1
    assert selected == row
    assert restored_projection.publication_authority is False


def test_candidate_unresolved_source_cannot_carry_blocked_history_or_its_limitation() -> None:
    refusal = {
        "run_id": "candidate-run",
        "artifact_status": "not_established",
        "limitation_code": "compiled_cycle_artifact_integrity_not_established",
    }
    assert not RunCandidateSimulationProjection.model_validate(refusal).acquisition_history
    for extra in (
        {"acquisition_history": [_wire_row()]},
        {"acquisition_history_limitation_code": "acquisition_action_history_not_observed"},
    ):
        with pytest.raises(ValidationError, match="candidate_projection_refusal_not_fail_closed"):
            RunCandidateSimulationProjection.model_validate({**refusal, **extra})


@pytest.mark.parametrize("field_name", tuple(_REF_KINDS))
@pytest.mark.parametrize("corruption", ["missing", "wrong_kind", "wrong_media", "unselected"])
def test_candidate_blocked_history_rejects_unqualified_or_cross_bound_refs(
    field_name: str, corruption: str
) -> None:
    wire = _wire_row()
    ref = deepcopy(wire[field_name])
    if corruption == "missing":
        wire[field_name] = None
    elif corruption == "wrong_kind":
        ref["kind"] = "foreign.artifact"
        wire[field_name] = ref
    elif corruption == "wrong_media":
        ref["media_type"] = "application/octet-stream"
        wire[field_name] = ref
    else:
        ref["manifest_profile_sha256"] = None
        wire[field_name] = ref
    with pytest.raises(ValidationError):
        RunCandidateBlockedAcquisitionHistoryEntryV1.model_validate(wire)


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("terminal_outcome", "candidate_reentry_completed"),
        ("simulation_status", "joint_simulated"),
        ("scheduler_action", "advance"),
        ("blocker_code", "provider_unavailable"),
        ("numerical_result_status", "resolved"),
        ("currentness_status", "current"),
        ("authority_purpose", "publication"),
        ("publication_authority", True),
        ("action_generation", True),
        ("source_job_id", 17),
        ("source_cycle_index", -1),
        ("continued_cycle_index", 4),
    ],
)
def test_candidate_blocked_history_fixes_status_authority_and_cycle_order(
    field_name: str, value: Any
) -> None:
    wire = _wire_row()
    wire[field_name] = value
    with pytest.raises(ValidationError):
        RunCandidateBlockedAcquisitionHistoryEntryV1.model_validate(wire)


def test_candidate_blocked_history_requires_distinct_new_source_and_same_origin() -> None:
    wire = _wire_row()
    wire["new_candidate_source_ref"] = deepcopy(wire["previous_n4_source_ref"])
    with pytest.raises(ValidationError, match="candidate_blocked_history_source_not_advanced"):
        RunCandidateBlockedAcquisitionHistoryEntryV1.model_validate(wire)

    wire = _wire_row()
    wire["expected_origin_source_ref"] = _ref("runtime.quality.n4_candidate_scenario_source", "a")
    with pytest.raises(ValidationError, match="candidate_blocked_history_origin_mismatch"):
        RunCandidateBlockedAcquisitionHistoryEntryV1.model_validate(wire)


@pytest.mark.parametrize(
    "field_name",
    [
        "n5_input_ref",
        "n5_execution_ref",
        "n5_result_ref",
        "candidate_simulation_n5_input_ref",
        "generic_n5_input_ref",
        "pending_action_phase_ref",
        "native_input_collection_ref",
        "owner_declared_profile_ref",
        "native_leaf_provider_selection",
    ],
)
def test_candidate_blocked_history_carries_no_n5_or_native_only_fields(field_name: str) -> None:
    wire = _wire_row()
    wire[field_name] = {}
    with pytest.raises(ValidationError):
        RunCandidateBlockedAcquisitionHistoryEntryV1.model_validate(wire)
