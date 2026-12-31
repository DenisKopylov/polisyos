"""Shared presence semantics for declared Scientist input contracts."""

from __future__ import annotations

import pytest

from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
from polisyos.scientist.orchestration.engine.protocol import (
    InputAwareNodeSpec,
    NodeInputCondition,
    NodeInputRule,
)
from polisyos.scientist.orchestration.engine.state import ExperimentState


def _metadata() -> ComponentMetadata:
    return ComponentMetadata(
        component_id=ComponentId.parse("scientist.input_rule_presence_test@1.0.0"),
        kind=ComponentKind.SCIENTIST_NODE,
        abi_targets={"world_abi": "1.x"},
        display_name="Input rule presence test",
        description="Presence and nullability behavior",
        capabilities=Capability.SCIENTIST_NODE,
    )


def _spec(*rules: NodeInputRule) -> InputAwareNodeSpec:
    return InputAwareNodeSpec(
        metadata=_metadata(),
        state_reads=[rule.path for rule in rules],
        input_rules=rules,
    )


@pytest.mark.parametrize(
    ("availability", "allow_null", "missing_accepted", "null_accepted"),
    [
        ("required", False, False, False),
        ("required", True, False, True),
        ("optional", False, True, False),
        ("optional", True, True, True),
    ],
)
def test_presence_keeps_missing_and_explicit_null_distinct(
    availability: str,
    allow_null: bool,
    missing_accepted: bool,
    null_accepted: bool,
) -> None:
    rule = NodeInputRule(path="params.value", availability=availability, allow_null=allow_null)

    assert rule.accepts_presence({}) is missing_accepted
    assert rule.accepts_presence({"params.value": None}) is null_accepted
    assert rule.accepts_presence({"params.value": "present"}) is True


def test_read_input_facts_preserves_null_omits_missing_and_resolves_list_indexes() -> None:
    rules = (
        NodeInputRule(path="run_id"),
        NodeInputRule(path="params.selector", availability="optional", allow_null=True),
        NodeInputRule(path="params.nullable", availability="optional", allow_null=True),
        NodeInputRule(path="params.absent", availability="optional", allow_null=True),
        NodeInputRule(path="params.rows.0.owner", availability="optional"),
    )
    spec = _spec(*rules)
    state = ExperimentState(
        run_id="run-1",
        params={"selector": None, "nullable": None, "rows": [{"owner": "team-a"}]},
    )

    facts = spec.read_input_facts(state)

    assert facts["run_id"] == "run-1"
    assert "params.selector" in facts and facts["params.selector"] is None
    assert "params.nullable" in facts and facts["params.nullable"] is None
    assert "params.absent" not in facts
    assert facts["params.rows.0.owner"] == "team-a"
    assert rules[1].accepts_presence(facts) is True
    assert rules[3].accepts_presence(facts) is True


def test_required_when_uses_all_conditions_and_requires_non_null_input() -> None:
    mode = NodeInputCondition(path="params.mode", operator="equals", value="selected")
    scope = NodeInputCondition(path="params.scope", operator="present")
    rule = NodeInputRule(
        path="params.bundle",
        availability="optional",
        allow_null=True,
        required_when=(mode, scope),
    )

    assert rule.accepts_presence({"params.mode": "selected", "params.scope": "local"}) is False
    assert (
        rule.accepts_presence(
            {"params.mode": "selected", "params.scope": "local", "params.bundle": None}
        )
        is False
    )
    assert (
        rule.accepts_presence(
            {
                "params.mode": "selected",
                "params.scope": "local",
                "params.bundle": {"artifact": "bound"},
            }
        )
        is True
    )
    assert rule.accepts_presence({"params.mode": "other", "params.scope": "local"}) is True
    assert rule.accepts_presence({"params.mode": "selected", "params.scope": None}) is True


def test_required_when_equality_does_not_conflate_boolean_and_integer() -> None:
    condition = NodeInputCondition(path="params.selected", operator="equals", value=1)
    assert type(condition.value) is int
    rule = NodeInputRule(
        path="params.bundle",
        availability="optional",
        allow_null=True,
        required_when=(condition,),
    )

    assert rule.accepts_presence({"params.selected": True}) is True
    assert rule.accepts_presence({"params.selected": 1}) is False


@pytest.mark.parametrize(
    "mutation",
    [
        {"state_reads": ["params.selection", "params.bundle"]},
        {"state_reads": ["params.selection", "params.selection"]},
        {"input_rules": (NodeInputRule(path="params.selection", availability="optional"),) * 2},
        {
            "input_rules": (
                NodeInputRule(
                    path="params.selection",
                    availability="optional",
                    required_when=(NodeInputCondition(path="params.bundle", operator="present"),),
                ),
            )
        },
    ],
)
def test_read_input_facts_revalidates_copied_contract_population(
    mutation: dict[str, object],
) -> None:
    valid = _spec(NodeInputRule(path="params.selection", availability="optional"))
    copied = valid.model_copy(update=mutation)

    with pytest.raises(ValueError):
        copied.read_input_facts(ExperimentState(run_id="run-1"))
