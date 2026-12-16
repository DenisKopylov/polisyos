from __future__ import annotations

import logging

import pytest

from polisyos.core.artifacts.manifest import SchemaInfo, input_ref_from_artifact_ref
from polisyos.core.artifacts.store import PutOptions
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.scientist.governance.report import GovernanceReport, load_governance_report_artifact
from polisyos.scientist.nodes.builtins.decide._decision_packet_contracts import (
    _DecisionPacketBuildRequest,
)
from polisyos.scientist.nodes.builtins.decide.decision_packet.builder import (
    BuildDecisionPacketNode,
    __build_packet_payload__,
    _GovernanceReportIntakeRefusal,
)
from polisyos.scientist.nodes.builtins.decide.decision_packet_support import ReplayReadiness
from polisyos.scientist.nodes.builtins.decide.policy_runtime_artifacts import (
    _load_governance_report_from_ref_impl,
    _load_governance_report_impl,
)
from polisyos.scientist.nodes.builtins.decide.run_policy_promotion import (
    _load_governance_report,
    _load_governance_report_from_ref,
)
from polisyos.scientist.nodes.builtins.planning.run_evaluator import RunEvaluatorNode
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_DECISION_PACKET_REF,
    REPORT_GOVERNANCE_REPORT_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState

_REPORT_PAYLOAD = {"schema_version": "1.0", "verdict": "approve", "issues": []}
_GOVERNANCE_SCHEMA = SchemaInfo(
    name="polisyos.scientist.GovernanceReport",
    version="1.0",
)


def _put_governance_report(store, *, schema: SchemaInfo | None = _GOVERNANCE_SCHEMA):
    return store.put_json(
        _REPORT_PAYLOAD,
        PutOptions(
            kind="scientist.governance_report",
            media_type="application/json",
            schema=schema,
        ),
        return_selected_profile=True,
    )


def _packet_request() -> _DecisionPacketBuildRequest:
    return _DecisionPacketBuildRequest(
        seed=1,
        inputs_section={},
        artifacts_section={},
        readiness=ReplayReadiness.INCOMPLETE,
        strategy_hint="test",
        policy_summary="test policy",
        intervention_count=0,
    )


def _context_and_state(store, ref=None):
    run_id = "governance-owner-admission"
    registry_bundle = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
    ctx = ExecutionContext(
        store=store,
        run=RunContext.start(store=store, registry_bundle=registry_bundle, run_id=run_id),
        logger=logging.getLogger("test.governance-owner-admission"),
    )
    state = ExperimentState(
        run_id=run_id,
        reports_index=({REPORT_GOVERNANCE_REPORT_REF: ref} if ref is not None else {}),
    )
    return ctx, state


def _execute_current_governance_and_packet(ctx, state):
    """Run the registered producer and recover the packet's exact input state."""
    from dataclasses import replace

    from polisyos.scientist.nodes.builtins.governance.run_governance import RunGovernanceNode
    from polisyos.scientist.orchestration.engine.context import (
        _EngineInvocationBinding,
        _load_engine_owned_invocation_input_state,
    )
    from polisyos.scientist.orchestration.engine.executor import WorkflowExecutor
    from polisyos.scientist.orchestration.engine.registry import NodeRegistry
    from polisyos.scientist.orchestration.workflows.policy_design import (
        policy_design_workflow_spec,
    )

    registry = NodeRegistry()
    registry.register(RunGovernanceNode())
    registry.register(BuildDecisionPacketNode())
    selected = policy_design_workflow_spec()
    invocations = {item.alias: item for item in selected.nodes}
    workflow = selected.model_copy(
        update={
            "nodes": [
                invocations["run_governance"].model_copy(update={"depends_on": []}),
                invocations["build_decision_packet"].model_copy(
                    update={"depends_on": ["run_governance"]}
                ),
            ],
            "required_binds": ["run_id"],
        }
    )
    result = WorkflowExecutor(ctx, registry).execute(workflow, state)
    assert [(node.alias, node.status) for node in result.report.nodes] == [
        ("run_governance", "ok"),
        ("build_decision_packet", "ok"),
    ]
    assert ARTIFACT_DECISION_PACKET_REF in result.state.artifacts_index

    packet_attempt = next(
        item
        for item in ctx.run.read_runtime_invocation_attempts()
        if item.basis.node_alias == "build_decision_packet"
    )
    packet_input_ctx = replace(
        ctx,
        _engine_invocation=_EngineInvocationBinding(
            run_id=packet_attempt.basis.run_id,
            attempt_id=packet_attempt.basis.attempt_id,
            basis_ref=packet_attempt.basis_ref,
            require_successful_completion=True,
        ),
    )
    packet_input_state = _load_engine_owned_invocation_input_state(packet_input_ctx, result.state)
    assert packet_input_state is not None
    return result, packet_input_state


def test_all_governance_consumers_accept_the_current_owner_profile(
    cas_store,
) -> None:
    """The selected producer's bound report is admitted at its exact consumer input."""
    execution_context, initial_state = _context_and_state(cas_store)
    workflow_result, current_state = _execute_current_governance_and_packet(
        execution_context, initial_state
    )
    ref = current_state.reports_index[REPORT_GOVERNANCE_REPORT_REF]
    assert ref.manifest_profile_sha256 is not None

    from polisyos.scientist.governance.report_currentness import resolve_current_governance_report

    admission = resolve_current_governance_report(execution_context, current_state, ref)
    assert admission.status == "current", admission.reason_code
    expected = load_governance_report_artifact(cas_store, ref)
    assert expected.schema_version == "2.0"
    assert expected.invocation_binding is not None
    assert _load_governance_report_impl(execution_context, current_state) == expected
    assert _load_governance_report_from_ref_impl(execution_context, ref) == expected
    assert _load_governance_report(execution_context, current_state) == expected
    assert _load_governance_report_from_ref(execution_context, current_state, ref) == expected

    packet, packet_report = __build_packet_payload__(
        execution_context, current_state, _packet_request()
    )
    assert packet_report == expected
    assert packet["governance"]["verdict"] == "approve"
    assert packet["governance"]["currentness"] == "current"
    assert packet["governance"]["issues"] == expected.issues
    assert "NORMATIVE_RESULT_MISSING" in {issue["code"] for issue in expected.issues}
    assert packet["governance"]["links"] == expected.links.model_dump(mode="json")

    evaluator = RunEvaluatorNode().execute(execution_context, current_state)
    assert not any(
        event.code
        in {
            "EVALUATOR_GOVERNANCE_REPORT_INVALID",
            "EVALUATOR_GOVERNANCE_REPORT_NOT_CURRENT",
        }
        for event in evaluator.events
    )
    assert evaluator.state.params["evaluator_verdict"] == "APPROVE"
    evaluator_ref = evaluator.state.evaluator_report_ref
    assert evaluator_ref is not None
    assert cas_store.get_manifest(evaluator_ref).inputs == [
        input_ref_from_artifact_ref(ref, role="governance_report")
    ]
    assert ARTIFACT_DECISION_PACKET_REF in workflow_result.state.artifacts_index


def test_governance_reader_preserves_existing_profileless_owner_manifest(cas_store) -> None:
    """Existing 1.0 reports remain readable when their selector predates profile refs."""
    legacy_ref = cas_store.put_json(
        _REPORT_PAYLOAD,
        PutOptions(
            kind="scientist.governance_report",
            media_type="application/json",
            schema=_GOVERNANCE_SCHEMA,
        ),
    )

    assert legacy_ref.manifest_profile_sha256 is None
    expected = GovernanceReport(**_REPORT_PAYLOAD)
    assert load_governance_report_artifact(cas_store, legacy_ref) == expected

    execution_context, state = _context_and_state(cas_store, legacy_ref)
    assert _load_governance_report_from_ref_impl(execution_context, legacy_ref) == expected
    assert _load_governance_report_impl(execution_context, state) is None
    assert _load_governance_report(execution_context, state) is None
    assert _load_governance_report_from_ref(execution_context, state, legacy_ref) is None


def test_all_governance_consumers_reject_same_bytes_under_foreign_schema(
    cas_store,
) -> None:
    """A matching kind and payload do not make an unrelated manifest schema admissible."""
    foreign_ref = _put_governance_report(
        cas_store,
        schema=SchemaInfo(name="polisyos.scientist.UnrelatedApproval", version="9.9"),
    )
    execution_context, state = _context_and_state(cas_store, foreign_ref)

    with pytest.raises(ValueError):
        _load_governance_report_from_ref_impl(execution_context, foreign_ref)

    assert _load_governance_report_impl(execution_context, state) is None
    assert _load_governance_report(execution_context, state) is None
    assert _load_governance_report_from_ref(execution_context, state, foreign_ref) is None

    packet, packet_report = __build_packet_payload__(execution_context, state, _packet_request())
    assert isinstance(packet_report, _GovernanceReportIntakeRefusal)
    assert packet_report.reason_code == "governance_report_owner_profile_invalid"
    assert packet_report.artifact_ref == str(foreign_ref.artifact_id)
    assert packet["governance"] is None

    evaluator = RunEvaluatorNode().execute(execution_context, state)
    assert any(
        event.code == "EVALUATOR_GOVERNANCE_REPORT_NOT_CURRENT" for event in evaluator.events
    )
    assert evaluator.state.params["evaluator_verdict"] != "APPROVE"


def test_decision_packet_node_fails_closed_for_supplied_foreign_governance_profile(
    cas_store,
) -> None:
    """An invalid supplied report cannot disappear into the packet's optional path."""
    foreign_ref = _put_governance_report(
        cas_store,
        schema=SchemaInfo(name="polisyos.scientist.UnrelatedApproval", version="9.9"),
    )
    execution_context, state = _context_and_state(cas_store, foreign_ref)

    outcome = BuildDecisionPacketNode().execute(execution_context, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert outcome.error.code == "governance_report_not_established"
    assert outcome.error.details["governance_report_status"] == "not_established"
    assert outcome.error.details["artifact_ref"] == str(foreign_ref.artifact_id)


def test_absent_governance_report_keeps_candidate_build_path(cas_store) -> None:
    """True absence remains optional and does not trigger the supplied-ref refusal."""
    execution_context, state = _context_and_state(cas_store)

    outcome = BuildDecisionPacketNode().execute(execution_context, state)

    assert outcome.status == "ok"
    assert ARTIFACT_DECISION_PACKET_REF in outcome.state.artifacts_index
