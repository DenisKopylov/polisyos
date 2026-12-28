"""Workflow input values retain their type through persisted canonical bytes."""

from decimal import Decimal

import pytest
from pydantic import ValidationError

from polisyos.core.canon import CanonSpec, from_canonical_bytes, to_canonical_bytes
from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec


def test_workflow_params_roundtrip_preserves_typed_numbers_and_legacy_strings() -> None:
    workflow = WorkflowSpec.model_validate(
        {
            "workflow_id": "typed_parameters",
            "nodes": [
                {
                    "alias": "node",
                    "node_id": "scientist.node_noop@1.0.0",
                    "params": {
                        "float_input": 0.25,
                        "decimal_input": Decimal("0.75"),
                        "legacy_string": "0.25",
                        "integer": 2,
                        "boolean": True,
                        "empty": None,
                    },
                }
            ],
        }
    )
    encoded = to_canonical_bytes(workflow.model_dump(mode="python"), CanonSpec(forbid_floats=False))
    restored = WorkflowSpec.model_validate(from_canonical_bytes(encoded))
    assert restored == workflow
    values = restored.nodes[0].params
    assert type(values["float_input"]) is Decimal
    assert type(values["decimal_input"]) is Decimal
    assert values["legacy_string"] == "0.25"
    assert type(values["integer"]) is int
    assert type(values["boolean"]) is bool
    assert values["empty"] is None


@pytest.mark.parametrize("timeout_s", [3600.0, 3601.0, 86_400.0])
def test_node_timeout_accepts_finite_positive_owner_budgets(timeout_s: float) -> None:
    invocation = NodeInvocation(
        alias="node",
        node_id="scientist.node_noop@1.0.0",
        timeout_s=timeout_s,
    )

    assert invocation.timeout_s == timeout_s


@pytest.mark.parametrize("timeout_s", [0.0, 0.99, float("inf"), float("-inf"), float("nan")])
def test_node_timeout_rejects_nonpositive_or_nonfinite_values(timeout_s: float) -> None:
    with pytest.raises(ValidationError):
        NodeInvocation(
            alias="node",
            node_id="scientist.node_noop@1.0.0",
            timeout_s=timeout_s,
        )


def test_legacy_workflow_spec_with_historical_timeout_remains_readable() -> None:
    workflow = WorkflowSpec.model_validate(
        {
            "schema_version": "1.0",
            "workflow_id": "legacy_timeout",
            "nodes": [
                {
                    "alias": "node",
                    "node_id": "scientist.node_noop@1.0.0",
                    "timeout_s": 3600.0,
                }
            ],
        }
    )

    assert workflow.schema_version == "1.0"
    assert workflow.nodes[0].timeout_s == 3600.0
