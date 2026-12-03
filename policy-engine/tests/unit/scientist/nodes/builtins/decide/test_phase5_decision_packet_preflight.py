from __future__ import annotations

import logging
from pathlib import Path

import pytest

from polisyos.core.artifacts import PutOptions, SchemaInfo, ensure_ir_artifact_store
from polisyos.core.artifacts.manifest import ArtifactTenantContextInfo, artifact_ref_identity_key
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.canon import from_canonical_bytes
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.core.security import tenant_scope
from polisyos.ir.governance.validation import load_validation_report
from polisyos.ir.registry.refs import ValidationReportRef
from polisyos.scientist.governance.report import load_governance_report_artifact
from polisyos.scientist.nodes.builtins.decide.build_decision_packet import BuildDecisionPacketNode
from polisyos.scientist.nodes.builtins.decide.decision_packet.basis_sections import (
    _load_normative_frame_payload,
)
from polisyos.scientist.nodes.builtins.governance.run_governance import RunGovernanceNode
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_DECISION_PACKET_REF,
    ARTIFACT_JUDGE_VERDICT_REF,
    ARTIFACT_VALIDATION_REPORT_REF,
    INPUT_REGISTRY_BUNDLE_REF,
    INPUT_TRINITY_BUNDLE_REF,
    REPORT_GOVERNANCE_REPORT_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.executor import (
    NodeRunRecord,
    WorkflowExecutionResult,
    WorkflowExecutor,
)
from polisyos.scientist.orchestration.engine.registry import NodeRegistry
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.workflows.policy_design import policy_design_workflow_spec


def _passing_judge_verdict() -> dict[str, object]:
    return {
        "per_judge": {
            name: {"judge_name": name, "passed": True, "is_fatal": True}
            for name in (
                "structural",
                "statistical",
                "robustness",
                "governance",
                "reproducibility",
                "compute",
            )
        },
        "composite_decision": "promote",
        "blocking_failures": [],
        "warnings": [],
    }


def test_normative_frame_reopens_selected_trinity_view_for_current_owner(tmp_path: Path) -> None:
    """The normative reader retains the owner's view of shared content bytes."""
    frame = {"jurisdiction": "fixture"}
    bundle = {"problem_frame": {"normative_frame": frame}}
    selections = {}
    for tenant in ("tenant-a", "tenant-b"):
        with tenant_scope(None, tenant_id=tenant, cell_id="cell"):
            store = FileSystemCAS(tmp_path, tenant_id=tenant, cell_id="cell")
            selections[tenant] = store.put_json(
                bundle,
                PutOptions(
                    kind="ir.trinity_bundle",
                    media_type="application/json",
                    schema=SchemaInfo(name="polisyos.ir.TrinityBundle", version="1.0"),
                    tenant_context=ArtifactTenantContextInfo(tenant_id=tenant, cell_id="cell"),
                ),
                return_selected_profile=True,
            )
    own, foreign = selections["tenant-b"], selections["tenant-a"]
    assert own.artifact_id == foreign.artifact_id
    assert own.manifest_profile_sha256 != foreign.manifest_profile_sha256
    with tenant_scope(None, tenant_id="tenant-b", cell_id="cell"):
        registry = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
        run = RunContext.start(store=store, registry_bundle=registry, run_id="R_normative_frame")
        ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger(__name__))
        fields = {"inputs": {INPUT_TRINITY_BUNDLE_REF: str(own.artifact_id)}}
        assert _load_normative_frame_payload(ctx, fields, selected_trinity_ref=own) == frame
        assert _load_normative_frame_payload(ctx, fields, selected_trinity_ref=foreign) is None
        fields["inputs"][INPUT_TRINITY_BUNDLE_REF] = "sha256:" + "0" * 64
        with pytest.raises(ValueError, match="decision_normative_frame_trinity_binding_mismatch"):
            _load_normative_frame_payload(ctx, fields, selected_trinity_ref=own)


def _run_phase5_packet(
    tmp_path: Path,
    *,
    params: dict[str, object],
) -> tuple[FileSystemCAS, WorkflowExecutionResult, NodeRunRecord]:
    store = FileSystemCAS(tmp_path)
    registry_bundle = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
    run_id = "R_phase5_packet"
    run = RunContext.start(store=store, registry_bundle=registry_bundle, run_id=run_id)
    ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger("test.phase5.packet"))

    registry = NodeRegistry()
    registry.register(RunGovernanceNode())
    registry.register(BuildDecisionPacketNode())
    selected_workflow = policy_design_workflow_spec()
    invocations = {item.alias: item for item in selected_workflow.nodes}
    workflow = selected_workflow.model_copy(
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
    state = ExperimentState(
        run_id=run_id,
        inputs={INPUT_REGISTRY_BUNDLE_REF: registry_bundle},
        params=params,
    )
    result = WorkflowExecutor(ctx, registry).execute(workflow, state)
    governance_record, packet_record = result.report.nodes
    assert governance_record.alias == "run_governance"
    assert governance_record.status == "ok", governance_record.error
    assert packet_record.alias == "build_decision_packet"

    reader = FileSystemCAS.open_existing_read_only(tmp_path)
    governance_ref = result.state.reports_index[REPORT_GOVERNANCE_REPORT_REF]
    governance = load_governance_report_artifact(reader, governance_ref)
    binding = governance.invocation_binding
    assert governance.schema_version == "2.0"
    assert binding is not None
    attempt = next(
        item
        for item in run.read_runtime_invocation_attempts()
        if item.basis.node_alias == "run_governance"
    )
    assert binding.run_id == run_id
    assert binding.attempt_id == attempt.basis.attempt_id
    assert binding.attempt_basis_ref == attempt.basis_ref
    assert attempt.outcome is not None
    assert attempt.outcome.status == "ok"
    assert artifact_ref_identity_key(governance_ref) in {
        artifact_ref_identity_key(ref) for ref in attempt.outcome.output_refs
    }
    return store, result, packet_record


def test_decision_packet_persists_phase5_validation_ref_on_pass(tmp_path: Path) -> None:
    _, result, packet_record = _run_phase5_packet(
        tmp_path,
        params={"judge_verdict": _passing_judge_verdict()},
    )

    assert packet_record.status == "ok", packet_record.error
    artifacts = result.state.artifacts_index
    packet_ref = artifacts[ARTIFACT_DECISION_PACKET_REF]
    validation_ref = artifacts[ARTIFACT_VALIDATION_REPORT_REF]
    judge_ref = artifacts[ARTIFACT_JUDGE_VERDICT_REF]
    reader = FileSystemCAS.open_existing_read_only(tmp_path)
    packet = from_canonical_bytes(reader.get_bytes(packet_ref))
    report = load_validation_report(
        ensure_ir_artifact_store(reader),
        ValidationReportRef.model_validate(validation_ref.model_dump(mode="json")),
    )
    assert packet["governance"]["currentness"] == "current"
    assert packet["validation_report_ref"] == validation_ref.model_dump(mode="json")
    assert packet["judge_verdict_ref"] == judge_ref.model_dump(mode="json")
    assert report.judge_verdict_ref == str(judge_ref.artifact_id)
    assert packet["validation"]["verdict"] == report.verdict
    assert packet["validation"]["readiness"] == report.readiness
    assert (report.verdict, report.readiness) in {("pass", "ready"), ("warn", "monitor")}
    assert not report.gate_failures
    judges = next(
        component for component in report.phase5_components if component.name == "six_judges"
    )
    assert judges.status == "pass"


def test_decision_packet_is_not_persisted_when_phase5_blocks(tmp_path: Path) -> None:
    store, result, packet_record = _run_phase5_packet(
        tmp_path,
        params={"phase5_enforce_publication": True},
    )

    assert packet_record.status == "fail"
    assert packet_record.error is not None
    assert packet_record.error.code == "phase5_validation_failed"
    assert ARTIFACT_DECISION_PACKET_REF not in result.state.artifacts_index
    inventory = store.manifest_inventory_snapshot(kind="scientist.decision_packet")
    assert inventory.verdict == "pass", inventory.reason
    assert not inventory.entries
    validation_ref = next(
        ref for ref in packet_record.artifacts if ref.kind == "scientist.validation_report"
    )
    judge_ref = next(
        ref for ref in packet_record.artifacts if ref.kind == "scientist.judge_verdict"
    )
    reader = FileSystemCAS.open_existing_read_only(tmp_path)
    report = load_validation_report(
        ensure_ir_artifact_store(reader),
        ValidationReportRef.model_validate(validation_ref.model_dump(mode="json")),
    )
    assert packet_record.error.details["validation_report_ref"] == str(validation_ref.artifact_id)
    assert report.judge_verdict_ref == str(judge_ref.artifact_id)
    assert report.verdict == "blocked"
    judges = next(
        component for component in report.phase5_components if component.name == "six_judges"
    )
    assert judges.status == "blocked"
    assert report.gate_failures == judges.blockers
