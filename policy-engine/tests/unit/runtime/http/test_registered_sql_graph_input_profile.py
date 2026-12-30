"""Pin the deliberately narrow registered SQL state-vector graph profile."""

from types import SimpleNamespace

import pytest

from polisyos.runtime.http.services.control.registered_sql_graph_input import (
    RegisteredSQLStateVectorGraphInput,
    RegisteredSQLStateVectorSelection,
)


def test_registered_sql_state_vector_producer_refuses_multiple_methods(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The current source-use consumer proves one method invocation only."""
    selection = RegisteredSQLStateVectorSelection(
        schema_version="1.0",
        ports={"baseline": "baseline", "scenario": "scenario"},
    )
    producer = RegisteredSQLStateVectorGraphInput(
        selection=selection,
        registered_sql_admission_ref=object(),  # type: ignore[arg-type]
        current_snapshot=lambda: object(),  # type: ignore[return-value]
        tenant_context=None,  # type: ignore[arg-type]
        run_id="multi-method-refusal",
    )
    producer._compiled = (SimpleNamespace(schema_version="1.3"), object())  # type: ignore[assignment]
    graph = SimpleNamespace(
        schema_version="0.3",
        nodes=(
            SimpleNamespace(node_kind="method", input_ports={}),
            SimpleNamespace(node_kind="method", input_ports={}),
        ),
    )
    monkeypatch.setattr(
        producer,
        "_open_compiled",
        lambda *_args, **_kwargs: (object(), graph, object()),
    )

    with pytest.raises(
        ValueError,
        match="registered_sql_state_vector_graph_profile_not_supported",
    ):
        producer.prepare_execution(object(), object(), derived_tenant_context=None)


def test_keyed_rule_intake_guard_is_limited_to_registered_sql_source() -> None:
    """Other source profiles retain their existing rule validation owners."""
    from polisyos.runtime.http.services.control.run_lifecycle import (
        _request_has_unselected_keyed_sql_state_vector_rules,
    )

    keyed_rules = [
        {"binding_id": "baseline", "entity_id_source_path": "agent_id"},
        {"binding_id": "scenario", "entity_id_source_path": "agent_id"},
    ]
    assert _request_has_unselected_keyed_sql_state_vector_rules(
        {"foundry_input_binding_rules": keyed_rules},
        data_source_key="registered_sql_admission_ref",
    )
    assert _request_has_unselected_keyed_sql_state_vector_rules(
        {"foundry_input_binding_rules": [*keyed_rules, {"binding_id": "extra"}]},
        data_source_key="registered_sql_admission_ref",
    )
    assert not _request_has_unselected_keyed_sql_state_vector_rules(
        {
            "foundry_input_binding_rules": keyed_rules,
            "registered_sql_state_vectors": {"schema_version": "1.0", "ports": {}},
        },
        data_source_key="registered_sql_admission_ref",
    )
    assert not _request_has_unselected_keyed_sql_state_vector_rules(
        {"foundry_input_binding_rules": keyed_rules},
        data_source_key="data_snapshot_ref",
    )
    assert not _request_has_unselected_keyed_sql_state_vector_rules(
        {
            "foundry_input_binding_rules": [
                {"binding_id": "ordinary", "entity_id_source_path": None}
            ]
        },
        data_source_key="registered_sql_admission_ref",
    )


def test_workflow_launch_refuses_unselected_keyed_sql_rules_before_source_resolution() -> None:
    """A keyed SQL request cannot queue an unselected v1.1 staging path."""
    from polisyos.core.artifacts import ArtifactRef
    from polisyos.core.contracts.control import WorkflowRunRequest
    from polisyos.runtime.http.errors import RuntimeHTTPError
    from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService

    admission_ref = ArtifactRef(
        artifact_id="sha256:" + "a" * 64,
        kind="fabric.registered_sql_admission_binding",
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "b" * 64,
    )
    request = WorkflowRunRequest(
        data_source={"registered_sql_admission_ref": admission_ref},
        params={
            "foundry_input_binding_rules": [
                {
                    "binding_id": "baseline",
                    "source_path": "baseline",
                    "target_slot_id": "baseline",
                    "entity_id_source_path": "agent_id",
                },
                {
                    "binding_id": "scenario",
                    "source_path": "scenario",
                    "target_slot_id": "scenario",
                    "entity_id_source_path": "agent_id",
                },
            ]
        },
    )
    service = SimpleNamespace(_resolve_execution_policy=lambda **_kwargs: object())

    with pytest.raises(RuntimeHTTPError) as refused:
        ControlPlaneService.launch_workflow_run(service, request, principal=None)

    assert refused.value.code == "registered_sql_state_vector_selection_required"
