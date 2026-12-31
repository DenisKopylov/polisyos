"""Exercise declared Scientist input rules through the Phase-2 adapter."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from polisyos.core import canon as core_canon
from polisyos.pdc import OperationClass
from polisyos.runtime.quality.workspace.scientist_node_adapters import (
    AdapterApplicabilityEvaluation,
    ScientistNodeAdapter,
)
from polisyos.scientist.nodes.builtins.simulate.run_causal_evaluation import (
    RunCausalEvaluationNode,
)
from polisyos.scientist.orchestration.engine.protocol import (
    InputAwareNodeSpec,
    NodeInputCondition,
    NodeInputRule,
    NodeOutcome,
)
from polisyos.scientist.orchestration.engine.state import ExperimentState


@dataclass
class _ProbeNode:
    """Record whether an adapter passed its gate and called the node."""

    _spec: InputAwareNodeSpec
    calls: list[object] = field(default_factory=list)

    @property
    def spec(self) -> InputAwareNodeSpec:
        return self._spec

    def execute(self, ctx: object, state: object) -> NodeOutcome:
        self.calls.append(state)
        return NodeOutcome(status="ok", state=state)


def _adapter(node: object) -> ScientistNodeAdapter:
    return ScientistNodeAdapter.from_node(
        node,
        operation_id="phase2.input_rules.probe",
        operation_class=OperationClass.ESTIMATE,
        authority_transform={"kind": "weakens", "rule_ref": "policyos.gy.authority.v1"},
    )


def _mixed_spec(*, selector_value: str | int = "d2") -> InputAwareNodeSpec:
    """Keep optional, present-activated, and typed-equality inputs together."""
    metadata = RunCausalEvaluationNode().spec.metadata
    reads = [
        "run_id",
        "params",
        "params.selector",
        "params.activate",
        "params.count",
        "params.note",
        "inputs.bundle_ref",
    ]
    return InputAwareNodeSpec(
        metadata=metadata,
        state_reads=reads,
        state_writes=[],
        produces=[],
        input_rules=(
            NodeInputRule(path="run_id"),
            NodeInputRule(path="params"),
            NodeInputRule(path="params.selector", availability="optional", allow_null=True),
            NodeInputRule(path="params.activate", availability="optional", allow_null=True),
            NodeInputRule(
                path="params.count",
                availability="optional",
                allow_null=True,
                required_when=(
                    NodeInputCondition(
                        path="params.selector", operator="equals", value=selector_value
                    ),
                ),
            ),
            NodeInputRule(path="params.note", availability="optional", allow_null=True),
            NodeInputRule(
                path="inputs.bundle_ref",
                availability="optional",
                allow_null=True,
                required_when=(NodeInputCondition(path="params.activate", operator="present"),),
            ),
        ),
    )


def _evaluate(
    adapter: ScientistNodeAdapter, facts: dict[str, Any]
) -> AdapterApplicabilityEvaluation:
    return adapter.evaluate_applicability(
        workspace_id="ws-input-rules",
        invocation_id="invoke-input-rules",
        state_facts=facts,
        result_id="applicability-input-rules",
    )


def _contract_digest(adapter: ScientistNodeAdapter) -> str:
    payload = adapter.contract.model_dump(mode="json")
    encoded = core_canon.to_canonical_bytes(
        payload,
        core_canon.CanonSpec(forbid_floats=False, exclude_none=False),
    )
    return hashlib.sha256(encoded).hexdigest()


def test_real_causal_node_keeps_its_complete_read_set_and_runs_without_ukraine_inputs() -> None:
    """The real node's optional Ukraine inputs do not block ordinary use."""
    node = _ProbeNode(RunCausalEvaluationNode().spec)
    adapter = _adapter(node)
    state = ExperimentState(run_id="run-ordinary-causal", params={})
    facts = node.spec.read_input_facts(state)

    assert facts["run_id"] == state.run_id
    assert facts["params"] == {}
    assert "observational_data_ref" in facts and facts["observational_data_ref"] is None
    assert "causal_method_fqn" in facts and facts["causal_method_fqn"] is None
    assert "causal_method_params" in facts
    assert "params.ukraine_foundry_method_selection" not in facts
    assert "inputs.ukraine_foundry_method_input_bundle_ref" not in facts
    assert set(facts) <= set(node.spec.state_reads)

    rules_by_path = {rule.path: rule for rule in node.spec.input_rules}
    assert set(adapter.required_inputs) == {
        rule.path
        for rule in node.spec.input_rules
        if rule.availability == "required" and not rule.required_when
    }
    ports_by_path = {
        port.constraints["legacy_state_path"]: port for port in adapter.contract.consumes
    }
    assert set(ports_by_path) == set(node.spec.state_reads)
    for path, rule in rules_by_path.items():
        port = ports_by_path[path]
        assert port.constraints["input_contract"] == rule.model_dump(mode="json")
        assert port.multiplicity["min"] == (1 if rule.availability == "required" else 0)

    preconditions = {row["input_path"]: row for row in adapter.contract.formal_preconditions}
    assert set(preconditions) == set(node.spec.state_reads)
    for path, rule in rules_by_path.items():
        rendered = json.dumps(preconditions[path], sort_keys=True)
        for condition in rule.required_when:
            assert condition.path in rendered
            assert condition.operator in rendered
            if condition.value is not None:
                assert json.dumps(condition.value) in rendered

    evaluation = _evaluate(adapter, facts)
    assert evaluation.blocker is None
    execution = adapter.execute_candidate(
        ctx=None,
        state=state,
        workspace_id="ws-input-rules",
        invocation_id="invoke-ordinary-causal",
        cycle_index=0,
    )
    assert execution.blocker is None
    assert node.calls == [state]


def test_real_causal_node_blocks_d2_when_its_conditional_inputs_are_absent() -> None:
    """An explicit D2 selection activates its real input obligations."""
    node = _ProbeNode(RunCausalEvaluationNode().spec)
    adapter = _adapter(node)
    state = ExperimentState(
        run_id="run-d2-causal",
        params={
            "ukraine_foundry_method_selection": {
                "contract_key": "d2_panel_observational",
            }
        },
    )
    facts = node.spec.read_input_facts(state)
    evaluation = _evaluate(adapter, facts)
    failed = {row["input_path"] for row in evaluation.applicability.failed_preconditions}

    assert "observational_data_ref" in failed
    assert "causal_method_fqn" in failed
    assert "params.ukraine_foundry_method_selection.method_fqn" in failed
    assert "inputs.ukraine_foundry_method_input_bundle_ref" in failed
    assert evaluation.blocker is not None

    result = adapter.execute_candidate(
        ctx=None,
        state=state,
        workspace_id="ws-input-rules",
        invocation_id="invoke-d2-causal",
        cycle_index=0,
    )
    assert result.blocker is not None
    assert node.calls == []


def test_optional_null_is_allowed_until_its_declared_condition_is_active() -> None:
    node = _ProbeNode(_mixed_spec())
    adapter = _adapter(node)

    absent = _evaluate(adapter, {"run_id": "run", "params": {}})
    null_selector = _evaluate(
        adapter,
        {"run_id": "run", "params": {}, "params.selector": None, "params.activate": None},
    )
    active_null_target = _evaluate(
        adapter,
        {
            "run_id": "run",
            "params": {"selector": "d2", "activate": None},
            "params.selector": "d2",
            "params.activate": None,
            "params.count": None,
            "inputs.bundle_ref": None,
        },
    )

    assert absent.blocker is None
    assert null_selector.blocker is None
    assert {row["input_path"] for row in active_null_target.applicability.failed_preconditions} == {
        "params.count"
    }
    assert active_null_target.blocker is not None


def test_conditional_presence_activates_for_false_but_not_null() -> None:
    adapter = _adapter(_ProbeNode(_mixed_spec()))
    missing_selection = _evaluate(adapter, {"run_id": "run", "params": {}, "params.activate": None})
    explicit_false = _evaluate(adapter, {"run_id": "run", "params": {}, "params.activate": False})

    assert missing_selection.blocker is None
    assert explicit_false.blocker is not None
    assert explicit_false.blocker.missing_input == "inputs.bundle_ref"


def test_equality_condition_keeps_bool_distinct_from_integer() -> None:
    adapter = _adapter(_ProbeNode(_mixed_spec(selector_value=1)))
    boolean = _evaluate(
        adapter,
        {"run_id": "run", "params": {}, "params.selector": True, "params.activate": None},
    )
    integer = _evaluate(
        adapter,
        {"run_id": "run", "params": {}, "params.selector": 1, "params.activate": None},
    )

    assert boolean.blocker is None
    assert integer.blocker is not None
    assert integer.blocker.missing_input == "params.count"


def test_input_conditions_participate_in_the_adapter_contract_hash() -> None:
    first = _adapter(_ProbeNode(_mixed_spec(selector_value="d2")))
    changed = _adapter(_ProbeNode(_mixed_spec(selector_value="d3")))

    assert _contract_digest(first) != _contract_digest(changed)
