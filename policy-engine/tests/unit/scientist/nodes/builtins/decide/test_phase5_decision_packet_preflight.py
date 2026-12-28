from __future__ import annotations

import logging
from itertools import product
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    PutOptions,
    SchemaInfo,
    ensure_ir_artifact_store,
    load_core_json_artifact,
)
from polisyos.core.artifacts.manifest import (
    ArtifactRef,
    ArtifactTenantContextInfo,
    artifact_ref_identity_key,
)
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.core.security import tenant_scope
from polisyos.ir.analytics.fairness_audit_report import (
    persist_fairness_audit_report,
)
from polisyos.ir.governance.validation import ValidationReport, load_validation_report
from polisyos.ir.registry.refs import ValidationReportRef
from polisyos.scientist.governance.report import load_governance_report_artifact
from polisyos.scientist.methods.search.judge_stack import JudgeName, load_judge_verdict
from polisyos.scientist.nodes.builtins.decide.build_decision_packet import BuildDecisionPacketNode
from polisyos.scientist.nodes.builtins.decide.decision_packet.basis_sections import (
    _load_normative_frame_payload,
)
from polisyos.scientist.nodes.builtins.governance.run_governance import RunGovernanceNode
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_DECISION_PACKET_REF,
    ARTIFACT_FAIRNESS_AUDIT_REPORT_REF,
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
from polisyos.scientist.validation import FairnessIntersectionRequirement
from polisyos.scientist.validation.fairness_audit import (
    FairnessAuditConfig,
    FairnessAuditRunner,
    IntersectionalConfig,
    ProtectedAttributeConfig,
    StatisticalTestsConfig,
)
from tests.unit.foundry.validation.test_phase2_judge_stack import _phase5_judge_inputs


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
    store: FileSystemCAS | None = None,
    run_id: str = "R_phase5_packet",
    subject: dict[str, object] | None = None,
    artifacts_index: dict[str, ArtifactRef] | None = None,
) -> tuple[FileSystemCAS, WorkflowExecutionResult, NodeRunRecord]:
    store = store if store is not None else FileSystemCAS(tmp_path)
    registry_bundle = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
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
    inputs = {INPUT_REGISTRY_BUNDLE_REF: registry_bundle}
    if subject:
        for key in ("candidate_ref", "evaluation_ref"):
            inputs["policy_" + key] = ArtifactRef.model_validate(subject[key])
    state = ExperimentState(
        run_id=run_id,
        inputs=inputs,
        params=params,
        artifacts_index=artifacts_index or {},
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


def _persisted_packet_ref(store: FileSystemCAS) -> ArtifactRef:
    inventory = store.manifest_inventory_snapshot(kind="scientist.decision_packet")
    assert inventory.verdict == "pass", inventory.reason
    assert len(inventory.entries) == 2
    selected_entries = [
        entry for entry in inventory.entries if isinstance(entry.artifact_ref, ArtifactRef)
    ]
    unqualified_entries = [
        entry for entry in inventory.entries if not isinstance(entry.artifact_ref, ArtifactRef)
    ]
    assert len(selected_entries) == len(unqualified_entries) == 1
    selected, unqualified = selected_entries[0], unqualified_entries[0]
    selected_ref = selected.artifact_ref
    assert isinstance(selected_ref, ArtifactRef)
    assert selected_ref.manifest_profile_sha256 is not None
    assert selected_ref.kind == selected.manifest.kind == "scientist.decision_packet"
    assert selected_ref.media_type == selected.manifest.media_type == "application/json"
    assert selected_ref.artifact_id == selected.manifest.artifact_id
    assert selected_ref.manifest_profile_sha256 == selected.manifest_profile_sha256
    assert unqualified.artifact_ref == selected_ref.artifact_id
    assert unqualified.manifest == selected.manifest
    assert unqualified.manifest_profile_sha256 == selected.manifest_profile_sha256
    assert unqualified.manifest_sha256 == selected.manifest_sha256
    assert {str(entry.manifest.artifact_id) for entry in inventory.entries} == {
        str(selected_ref.artifact_id)
    }
    return selected_ref


def _assert_phase5_report_binds_packet(report: ValidationReport, packet_ref: ArtifactRef) -> None:
    basis = report.phase5_basis
    assert basis is not None
    assert basis.assessment == "recomputed"
    assert basis.target is not None
    selected = basis.target
    assert selected.artifact.artifact_id == str(packet_ref.artifact_id)
    assert selected.artifact.kind == packet_ref.kind == "scientist.decision_packet"
    assert selected.artifact.media_type == packet_ref.media_type == "application/json"
    assert selected.artifact.manifest_profile_sha256 == packet_ref.manifest_profile_sha256
    assert selected.payload_sha256 == str(packet_ref.artifact_id)
    assert basis.candidate_target_payload_sha256 == selected.payload_sha256


def _contains_key(value: object, key: str) -> bool:
    if isinstance(value, dict):
        return key in value or any(_contains_key(item, key) for item in value.values())
    if isinstance(value, list):
        return any(_contains_key(item, key) for item in value)
    return False


def _attach_readiness_view(
    store: FileSystemCAS,
    inputs: dict[str, object],
    *,
    conflict: bool = False,
) -> None:
    """Supply a selected report alongside the candidate's inline readiness."""
    from polisyos.ir.analytics.causal import DataReadinessReport, persist_data_readiness_report

    inline = DataReadinessReport.model_validate(inputs["data_readiness_report"])
    assert inline.can_run_estimation
    selected = (
        inline.model_copy(
            update={
                "decision": "block",
                "can_compile_estimation": False,
                "can_run_estimation": False,
            }
        )
        if conflict
        else inline
    )
    ref = persist_data_readiness_report(ensure_ir_artifact_store(store), selected)
    assert ref.manifest_profile_sha256 is not None
    inputs["data_readiness_report_ref"] = ref.model_dump(mode="json")


def test_decision_packet_phase5_binds_selected_persisted_packet(
    tmp_path: Path,
    monkeypatch,
) -> None:
    run_id = "R_phase5_packet"
    store = FileSystemCAS(tmp_path)
    judge_inputs = _phase5_judge_inputs(store, run_id, tmp_path, monkeypatch)
    _attach_readiness_view(store, judge_inputs)
    store, result, packet_record = _run_phase5_packet(
        tmp_path,
        subject=judge_inputs,
        params={"phase5_judge_input_bundle": judge_inputs},
        store=store,
        run_id=run_id,
    )

    assert packet_record.status == "ok", packet_record.error
    packet_ref = result.state.artifacts_index[ARTIFACT_DECISION_PACKET_REF]
    inventory_ref = _persisted_packet_ref(store)
    assert artifact_ref_identity_key(packet_ref) == artifact_ref_identity_key(inventory_ref)
    validation_ref = result.state.artifacts_index[ARTIFACT_VALIDATION_REPORT_REF]
    assert validation_ref.kind == "scientist.validation_report"
    assert validation_ref.manifest_profile_sha256 is not None
    assert any(ref == validation_ref for ref in packet_record.artifacts)
    judge_ref = next(
        ref for ref in packet_record.artifacts if ref.kind == "scientist.judge_verdict"
    )
    assert judge_ref.manifest_profile_sha256 is not None

    reader = FileSystemCAS.open_existing_read_only(tmp_path)
    packet_payload = load_core_json_artifact(
        reader,
        packet_ref,
        manifest_profile_sha256=packet_ref.manifest_profile_sha256,
    )
    assert not _contains_key(packet_payload, "validation_report_ref")
    assert not _contains_key(packet_payload, "judge_verdict_ref")
    assert not _contains_key(packet_payload, "phase5_validation")

    judge_verdict = load_judge_verdict(reader, judge_ref)
    assert set(judge_verdict.per_judge) == {judge.value for judge in JudgeName}
    assert all(item.passed for item in judge_verdict.per_judge.values())
    assert judge_verdict.composite_decision == "promote"
    assert judge_verdict.audit_log_ref is None
    assert judge_verdict.per_judge["reproducibility"].metrics["replay_match"] == 1.0
    assert judge_verdict.per_judge["reproducibility"].metrics["replay_complete"] == 1.0

    judge_manifest = reader.get_manifest(judge_ref)
    judge_edges = {edge.role: edge for edge in judge_manifest.inputs}
    expected_judge_edges = {
        "judge.candidate_ref": judge_inputs["candidate_ref"],
        "judge.evaluation_ref": judge_inputs["evaluation_ref"],
        "judge.replay_bundle_ref": judge_inputs["replay_bundle_ref"],
    }
    assert set(expected_judge_edges) | {"target_artifact"} <= set(judge_edges)
    for role, expected in expected_judge_edges.items():
        assert str(judge_edges[role].artifact_id) == expected["artifact_id"]
        assert judge_edges[role].manifest_profile_sha256 == expected["manifest_profile_sha256"]
    assert str(judge_edges["target_artifact"].artifact_id) == str(packet_ref.artifact_id)
    assert judge_edges["target_artifact"].manifest_profile_sha256 == (
        packet_ref.manifest_profile_sha256
    )
    assert all(edge.manifest_profile_sha256 is not None for edge in judge_manifest.inputs)

    report = load_validation_report(
        ensure_ir_artifact_store(reader),
        ValidationReportRef.model_validate(validation_ref.model_dump(mode="json")),
    )
    _assert_phase5_report_binds_packet(report, packet_ref)
    assert report.judge_verdict_ref == str(judge_ref.artifact_id)
    assert report.verdict in {"pass", "warn"}
    assert report.readiness in {"ready", "monitor"}
    assert not report.gate_failures
    judges = next(
        component for component in report.phase5_components if component.name == "six_judges"
    )
    warned = {name for name, verdict in judge_verdict.per_judge.items() if verdict.warnings}
    assert warned
    assert set(judges.warnings) == {f"Judge {name} reported limitations." for name in warned}
    assert judges.status == report.verdict == "warn"
    assert report.readiness == "monitor"
    report_edges = {edge.role: edge for edge in reader.get_manifest(validation_ref).inputs}
    assert str(report_edges["target_artifact"].artifact_id) == str(packet_ref.artifact_id)
    assert report_edges["target_artifact"].manifest_profile_sha256 == (
        packet_ref.manifest_profile_sha256
    )
    assert str(report_edges["judge_verdict_ref"].artifact_id) == str(judge_ref.artifact_id)
    assert report_edges["judge_verdict_ref"].manifest_profile_sha256 == (
        judge_ref.manifest_profile_sha256
    )
    assert (
        report_edges["judge.data_readiness_report_ref"].manifest_profile_sha256
        == (judge_inputs["data_readiness_report_ref"]["manifest_profile_sha256"])
    )
    assert report.phase5_reissue is not None
    assert report.phase5_reissue.status == "not_requested"


def test_decision_packet_phase5_blocks_when_case_intersection_is_lost_at_node_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = FileSystemCAS(tmp_path)
    run_id = "R_phase5_intersection_boundary"
    case_requirement = FairnessIntersectionRequirement(
        source="problem_statement",
        requirement_id="case-impact",
        source_ref="problem-frame:case-9#distributional-impact",
        attribute_names=["gender", "age_band"],
    )
    population_requirement = FairnessIntersectionRequirement(
        source="population_requirement",
        requirement_id="population-inclusion",
        source_ref="population:case-9#inclusion",
        attribute_names=["gender", "region"],
    )
    cells = list(product((0, 1), repeat=3))
    rows = [cell for cell in cells for _ in range(12)]
    protected = {
        name: [row[index] for row in rows]
        for index, name in enumerate(("gender", "age_band", "region"))
    }
    audit = (
        FairnessAuditRunner(
            FairnessAuditConfig(
                protected_attributes=[
                    ProtectedAttributeConfig(name=name) for name in ("gender", "age_band", "region")
                ],
                intersectional=IntersectionalConfig(
                    enabled=True,
                    max_order=3,
                    max_combinations=100,
                    max_row_groupings=10_000,
                    min_group_n=2,
                ),
                min_group_n=2,
                min_effective_n=2,
                causal_spec_required=False,
                require_pass_to_deploy=False,
                statistical_tests=StatisticalTestsConfig(
                    bootstrap_resamples=0,
                    random_seed=11,
                    multiple_comparison_correction="none",
                ),
            )
        )
        .run(
            y_true=[row[0] for row in rows],
            y_pred=[row[1] for row in rows],
            y_score=[0.8 if row[1] else 0.2 for row in rows],
            protected=protected,
            intersectional_requirements=(population_requirement,),
        )
        .report
    )
    fairness_ref = persist_fairness_audit_report(ensure_ir_artifact_store(store), audit)
    judge_inputs = _phase5_judge_inputs(store, run_id, tmp_path, monkeypatch)
    _attach_readiness_view(store, judge_inputs)

    _, result, packet_record = _run_phase5_packet(
        tmp_path,
        subject=judge_inputs,
        store=store,
        run_id=run_id,
        params={
            "phase5_judge_input_bundle": judge_inputs,
            "high_impact": True,
            "fairness_intersection_requirements": [
                case_requirement.model_dump(mode="json"),
                population_requirement.model_dump(mode="json"),
            ],
        },
        artifacts_index={ARTIFACT_FAIRNESS_AUDIT_REPORT_REF: fairness_ref},
    )

    assert packet_record.status == "fail"
    assert packet_record.error is not None
    assert packet_record.error.code == "phase5_validation_failed"
    validation_ref = next(
        ref for ref in packet_record.artifacts if ref.kind == "scientist.validation_report"
    )
    validation = load_validation_report(
        ensure_ir_artifact_store(FileSystemCAS.open_existing_read_only(tmp_path)),
        ValidationReportRef.model_validate(validation_ref.model_dump(mode="json")),
    )
    fairness = next(
        component for component in validation.phase5_components if component.name == "fairness"
    )
    assert fairness.status == "blocked"
    assert any(
        "did not consume every case and population" in blocker for blocker in fairness.blockers
    )
    assert ARTIFACT_DECISION_PACKET_REF not in result.state.artifacts_index


@pytest.mark.parametrize(
    "substitution", ["run", "profile", "candidate", "unbound", "swapped_subject", "readiness"]
)
def test_decision_packet_refuses_unrelated_judge_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, substitution: str
) -> None:
    store = FileSystemCAS(tmp_path)
    run_id = "R_phase5_packet"
    inputs = _phase5_judge_inputs(store, run_id, tmp_path, monkeypatch)
    from copy import deepcopy

    subject = deepcopy(inputs) if substitution != "unbound" else None
    if substitution == "run":
        inputs["run_id"] = "other_run"
    elif substitution == "readiness":
        _attach_readiness_view(store, inputs, conflict=True)
    elif substitution == "profile":
        ref = inputs["evaluation_ref"]
        assert isinstance(ref, dict)
        ref["manifest_profile_sha256"] = "sha256:" + "a" * 64
    elif substitution == "swapped_subject":
        assert subject is not None
        subject["evaluation_ref"] = subject["candidate_ref"]
    elif substitution == "candidate":
        candidate = inputs["candidate"]
        assert isinstance(candidate, dict)
        candidate["candidate_id"] = "another_candidate"
    _, result, record = _run_phase5_packet(
        tmp_path,
        subject=subject,
        store=store,
        run_id=run_id,
        params={
            "phase5_judge_input_bundle": inputs,
            "judge_verdict": _passing_judge_verdict(),
        },
    )
    assert record.status == "fail", record.error
    assert record.error is not None and record.error.code == "phase5_validation_failed"
    assert ARTIFACT_DECISION_PACKET_REF not in result.state.artifacts_index
    judge_ref = next(ref for ref in record.artifacts if ref.kind == "scientist.judge_verdict")
    verdict = load_judge_verdict(FileSystemCAS.open_existing_read_only(tmp_path), judge_ref)
    assert verdict.composite_decision == "reject"
    assert all(
        item.failure_card is not None
        and item.failure_card.failure_type == "phase5_judge_input_not_established"
        for item in verdict.per_judge.values()
    )


def test_decision_packet_phase5_rejects_spoofed_inline_six_pass_dict(tmp_path: Path) -> None:
    store, result, packet_record = _run_phase5_packet(
        tmp_path,
        params={"judge_verdict": _passing_judge_verdict()},
    )

    assert packet_record.status == "fail"
    assert packet_record.error is not None
    assert packet_record.error.code == "phase5_validation_failed"
    assert ARTIFACT_DECISION_PACKET_REF not in result.state.artifacts_index
    packet_ref = _persisted_packet_ref(store)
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
    _assert_phase5_report_binds_packet(report, packet_ref)
    assert report.judge_verdict_ref == str(judge_ref.artifact_id)
    judges = next(
        component for component in report.phase5_components if component.name == "six_judges"
    )
    assert judges.status == "blocked"
    assert any("Judge structural failed fatally." in blocker for blocker in judges.blockers)
    judge_verdict = load_judge_verdict(reader, judge_ref)
    assert judge_verdict.composite_decision == "reject"
    assert all(not item.passed for item in judge_verdict.per_judge.values())
    assert all(
        item.failure_card is not None
        and item.failure_card.failure_type == "phase5_judge_input_missing"
        for item in judge_verdict.per_judge.values()
    )


def test_decision_packet_phase5_block_keeps_stored_packet_unselected(tmp_path: Path) -> None:
    store, result, packet_record = _run_phase5_packet(
        tmp_path,
        params={"phase5_enforce_publication": True},
    )

    assert packet_record.status == "fail"
    assert packet_record.error is not None
    assert packet_record.error.code == "phase5_validation_failed"
    assert ARTIFACT_DECISION_PACKET_REF not in result.state.artifacts_index
    packet_ref = _persisted_packet_ref(store)
    assert packet_record.error.details["packet_candidate_ref"] == str(packet_ref.artifact_id)

    validation_ref = next(
        ref for ref in packet_record.artifacts if ref.kind == "scientist.validation_report"
    )
    judge_ref = next(
        ref for ref in packet_record.artifacts if ref.kind == "scientist.judge_verdict"
    )
    assert any(ref == validation_ref for ref in packet_record.artifacts)
    assert any(ref == judge_ref for ref in packet_record.artifacts)
    reader = FileSystemCAS.open_existing_read_only(tmp_path)
    report = load_validation_report(
        ensure_ir_artifact_store(reader),
        ValidationReportRef.model_validate(validation_ref.model_dump(mode="json")),
    )
    _assert_phase5_report_binds_packet(report, packet_ref)
    assert packet_record.error.details["validation_report_ref"] == str(validation_ref.artifact_id)
    assert report.judge_verdict_ref == str(judge_ref.artifact_id)
    assert report.verdict == "blocked"
    judges = next(
        component for component in report.phase5_components if component.name == "six_judges"
    )
    assert judges.status == "blocked"
    assert report.gate_failures == judges.blockers
