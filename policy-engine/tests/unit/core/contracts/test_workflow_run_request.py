"""A persisted workflow request must preserve the selected input on replay."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from polisyos.core.contracts.control import WorkflowRunRequest


def _ref(kind: str) -> dict[str, str]:
    return {
        "artifact_id": "sha256:" + "a" * 64,
        "kind": kind,
        "media_type": "application/json",
        "manifest_profile_sha256": "sha256:" + "b" * 64,
    }


def _replay(request: WorkflowRunRequest) -> dict[str, Any]:
    dumped = request.model_dump()
    assert WorkflowRunRequest.model_validate(dumped) == request
    raw = request.model_dump_json()
    restored = WorkflowRunRequest.model_validate_json(raw)
    assert restored == request
    assert restored.model_dump_json() == raw
    return request.model_dump(mode="json")


@pytest.mark.parametrize(
    ("key", "kind"),
    [
        ("data_snapshot_ref", "fabric.data_snapshot"),
        ("input_bindings_ref", "foundry.input_bindings"),
        ("data_view_request_ref", "ir.data_view_request"),
        ("registered_sql_admission_ref", "fabric.registered_sql_admission_binding"),
    ],
)
def test_selected_workflow_source_survives_planner_reuse(key: str, kind: str) -> None:
    source = _ref(kind)
    request = WorkflowRunRequest.model_validate(
        {
            "data_source": {key: source},
            "registry_bundle_ref": _ref("core.registry_bundle"),
            "params": {"preserve": None},
        }
    )
    dumped = _replay(request)
    assert dumped["data_source"][key] == source
    assert dumped["registry_bundle_ref"] == _ref("core.registry_bundle")
    assert dumped["params"] == {"preserve": None}
    if key != "data_view_request_ref":
        assert "data_view_request_ref" not in dumped["data_source"]
    rebuilt = WorkflowRunRequest.model_validate({**request.model_dump(), "params": {"run": 2}})
    assert rebuilt.data_source == request.data_source
    assert rebuilt.registry_bundle_ref == request.registry_bundle_ref


def test_replaying_omissions_preserves_explicit_null_refusal() -> None:
    source = {"data_snapshot_ref": "sha256:" + "c" * 64}
    dumped = _replay(WorkflowRunRequest.model_validate({"data_source": source}))
    assert "registry_bundle_ref" not in dumped
    assert "observational_input" not in dumped
    with pytest.raises(ValidationError, match="workflow_registry_bundle_ref_explicit_null"):
        WorkflowRunRequest.model_validate({**dumped, "registry_bundle_ref": None})
    with pytest.raises(ValidationError, match="workflow_data_view_request_selector_explicit_null"):
        WorkflowRunRequest.model_validate(
            {**dumped, "data_source": {**source, "data_view_request_ref": None}}
        )
    with pytest.raises(ValidationError, match="observational_input_explicit_null"):
        WorkflowRunRequest.model_validate({**dumped, "observational_input": None})


def test_durable_launch_owner_predicate_matches_supported_request_shapes() -> None:
    snapshot = "sha256:" + "c" * 64
    ordinary = WorkflowRunRequest.model_validate({"data_source": {"data_snapshot_ref": snapshot}})
    assert ordinary.uses_durable_ordinary_launch_owner
    assert ordinary.uses_durable_launch_owner

    fallback = WorkflowRunRequest.model_validate(
        {"data_source": {"input_bindings_ref": _ref("foundry.input_bindings")}}
    )
    assert not fallback.uses_durable_ordinary_launch_owner
    assert not fallback.uses_durable_launch_owner

    stress = WorkflowRunRequest.model_validate(
        {
            "data_source": {"data_snapshot_ref": snapshot},
            "stress_objective_intent": {
                "candidate_ref": _ref("policy.candidate"),
                "plan_ref": _ref("policy.plan"),
                "metric_id": "coverage",
                "unit": "share",
                "rule_spec": "coverage >= 0.8",
                "direction": "maximize",
                "threshold": 0.8,
            },
        }
    )
    assert not stress.uses_durable_ordinary_launch_owner
    assert stress.uses_durable_launch_owner


@pytest.mark.parametrize("successor", [False, True])
def test_observational_request_does_not_acquire_workflow_options(successor: bool) -> None:
    observation: dict[str, Any] = {
        "protocol": "method_input_envelope_v1",
        "source_ref": _ref("ir.observation_method_input"),
        "method": {"fqn": "causal.hte.forest_dr"},
    }
    if successor:
        observation["method"].update(version="2.0.0", params={"example": None})
        observation["hte_request"] = {
            "schema_version": "polisyos.runtime.observational_hte_request.v2",
            "estimand": "conditional_effect",
            "target_scope": "study_population",
            "outcome_variable_id": "response",
            "treatment_variable_id": "choice",
            "control_value": 0,
            "treated_value": 1,
            "alpha": 0.05,
        }
    request = WorkflowRunRequest.model_validate({"observational_input": observation})
    dumped = _replay(request)
    assert "data_source" not in dumped
    assert "checkpoint_policy" not in dumped
    assert dumped["observational_input"] == observation
    with pytest.raises(ValidationError, match="observational_input_unconsumed_request_fields"):
        WorkflowRunRequest.model_validate({**dumped, "checkpoint_policy": "strict"})
    with pytest.raises(ValidationError, match="workflow_data_source_explicit_null"):
        WorkflowRunRequest.model_validate({**dumped, "data_source": None})


@pytest.mark.parametrize(
    ("field", "reason"),
    [
        ("version", "observational_method_version_explicit_null"),
        ("params", "observational_method_params_explicit_null"),
        ("hte_request", "observational_hte_request_explicit_null"),
    ],
)
def test_explicit_null_does_not_request_default_method_options(field: str, reason: str) -> None:
    observation: dict[str, Any] = {
        "protocol": "method_input_envelope_v1",
        "source_ref": _ref("ir.observation_method_input"),
        "method": {"fqn": "causal.hte.forest_dr"},
    }
    target = observation if field == "hte_request" else observation["method"]
    target[field] = None
    with pytest.raises(ValidationError, match=reason):
        WorkflowRunRequest.model_validate({"observational_input": observation})


def test_workflow_serialization_preserves_request_schema_and_field_projection() -> None:
    schema = WorkflowRunRequest.model_json_schema(mode="serialization")
    assert set(schema["properties"]) == set(WorkflowRunRequest.model_fields)
    request = WorkflowRunRequest.model_validate(
        {
            "observational_input": {
                "protocol": "method_input_envelope_v1",
                "source_ref": _ref("ir.observation_method_input"),
                "method": {"fqn": "causal.hte.forest_dr"},
            }
        }
    )
    assert request.model_dump(include={"mode"}) == {"mode": "workflow"}
    assert request.model_dump(exclude_unset=True).keys() == {"observational_input"}
