from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from polisyos.scientist.nodes.builtins.decide.build_verified_policy_report import (
    BuildVerifiedPolicyReportNode,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_VERIFIED_POLICY_REPORT_REF,
)
from polisyos.scientist.orchestration.engine.state_branching import (
    branch_state as real_branch_state,
)
from polisyos.scientist.validation.phase5_preflight import Phase5PublicationResult
from polisyos.scientist.validation.policy_verified import PolicyOptionSet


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


def test_report_success(execution_context, minimal_state, artifact_ref_factory):
    """Exercise output wiring with isolated producer and Phase-5 stubs."""
    request_ref = artifact_ref_factory(kind="scientist.policy_request_frame")
    option_ref = artifact_ref_factory(kind="scientist.policy_option_set")
    report_ref = artifact_ref_factory(kind="scientist.source_verification_report")
    payload_ref = artifact_ref_factory(kind="scientist.verified_policy_report")
    validation_ref = artifact_ref_factory(kind="scientist.validation_report")
    publication = Phase5PublicationResult(
        validation_report=SimpleNamespace(verdict="pass", readiness="ready", gate_failures=[]),
        validation_ref=validation_ref,
        publishable=True,
        readiness="ready",
        currentness="recomputed",
    )

    mock_frame = MagicMock()
    mock_option_set = PolicyOptionSet(request_id="empty")
    mock_verification = MagicMock()
    mock_payload = MagicMock()
    mock_payload.verified_findings = [MagicMock()]
    mock_payload.needs_expert_review = False

    state = minimal_state.model_copy(deep=True)
    state.policy_request_ref = request_ref
    state.policy_option_set_ref = option_ref
    state.source_verification_report_ref = report_ref
    state.params["judge_verdict"] = _passing_judge_verdict()

    with (
        patch(
            "polisyos.scientist.nodes.builtins.decide.build_verified_policy_report.load_policy_request_frame",
            return_value=mock_frame,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.build_verified_policy_report.load_policy_option_set",
            return_value=mock_option_set,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.build_verified_policy_report.load_source_verification_report",
            return_value=mock_verification,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.build_verified_policy_report.build_verified_policy_report",
            return_value=mock_payload,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.build_verified_policy_report.persist_verified_policy_report",
            return_value=payload_ref,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.build_verified_policy_report._reissue_verified_policy_report_phase5",
            return_value=publication,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.build_verified_policy_report.enforce_phase5_publication",
            return_value=publication,
        ),
    ):
        outcome = BuildVerifiedPolicyReportNode().execute(execution_context, state)

    assert outcome.status == "ok"
    assert ARTIFACT_VERIFIED_POLICY_REPORT_REF in outcome.state.artifacts_index
    assert outcome.state.verified_policy_report_ref == payload_ref


def test_report_missing_inputs(execution_context, minimal_state):
    """When required refs are missing, returns skip."""
    outcome = BuildVerifiedPolicyReportNode().execute(execution_context, minimal_state)
    assert outcome.status == "skip"


def test_unbound_cached_report_is_cleared_before_missing_input_skip(
    execution_context, minimal_state, artifact_ref_factory
):
    """An ownerless cached ref cannot bypass report producer currentness."""
    ref = artifact_ref_factory(kind="scientist.verified_policy_report")
    state = minimal_state.model_copy(deep=True)
    state.verified_policy_report_ref = ref
    state.artifacts_index[ARTIFACT_VERIFIED_POLICY_REPORT_REF] = ref
    outcome = BuildVerifiedPolicyReportNode().execute(execution_context, state)
    assert outcome.status == "skip"
    assert outcome.state.verified_policy_report_ref is None
    assert ARTIFACT_VERIFIED_POLICY_REPORT_REF not in outcome.state.artifacts_index


def test_engine_owned_verified_report_cache_replays_sources(tmp_path, monkeypatch) -> None:
    """The report cache reuses only its selected source-bound producer output."""
    import logging

    import polisyos.scientist.nodes.builtins.decide.build_verified_policy_report as report_module
    from polisyos.core.artifacts import PutOptions, SchemaInfo
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.core.components import ComponentId
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.ir.governance.validation import load_validation_report
    from polisyos.ir.registry.refs import ValidationReportRef
    from polisyos.scientist.nodes.builtins import state_keys
    from polisyos.scientist.orchestration.engine.context import ExecutionContext
    from polisyos.scientist.orchestration.engine.executor import WorkflowExecutor
    from polisyos.scientist.orchestration.engine.registry import NodeRegistry
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec
    from polisyos.scientist.validation.policy_verified.models import (
        PolicyOption,
        PolicyOptionSet,
        PolicyRequestFrame,
        SourceVerificationReport,
        VerifiedPolicyReportRef,
        load_verified_policy_report,
        persist_policy_option_set,
        persist_policy_request_frame,
        persist_source_verification_report,
    )

    store = FileSystemCAS(tmp_path / "cas")
    bundle_ref = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
    run_id = "R_verified_policy_report_source_cache"
    run = RunContext.start(store=store, registry_bundle=bundle_ref, run_id=run_id)
    ctx = ExecutionContext(
        store=store,
        run=run,
        logger=logging.getLogger("test.nodes.verified_report_currentness"),
    )
    frame = PolicyRequestFrame(
        request_id="verified-report-cache",
        policy_question="How should the transport policy change?",
    )
    original_options = PolicyOptionSet(
        request_id=frame.request_id,
        hypothesis_options=[
            PolicyOption(
                option_id="hypothesis-a",
                title="Original hypothesis",
                summary="Original candidate only.",
                hypothesis_basis=True,
            )
        ],
    )
    frame_ref = persist_policy_request_frame(store, frame)
    option_ref = persist_policy_option_set(store, original_options)
    verification_ref = persist_source_verification_report(
        store,
        SourceVerificationReport(request_id=frame.request_id, needs_expert_review=True),
    )
    from tests.unit.foundry.validation.test_phase2_judge_stack import _phase5_judge_inputs

    node = BuildVerifiedPolicyReportNode()
    registry = NodeRegistry()
    registry.register(node)
    initial = ExperimentState(
        run_id=run_id,
        inputs={"registry_bundle_ref": bundle_ref},
        params={
            "phase5_judge_input_bundle": _phase5_judge_inputs(store, run_id, tmp_path, monkeypatch)
        },
        policy_request_ref=frame_ref,
        policy_option_set_ref=option_ref,
        source_verification_report_ref=verification_ref,
        artifacts_index={
            state_keys.ARTIFACT_POLICY_REQUEST_FRAME_REF: frame_ref,
            state_keys.ARTIFACT_POLICY_OPTION_SET_REF: option_ref,
            state_keys.ARTIFACT_SOURCE_VERIFICATION_REPORT_REF: verification_ref,
        },
    )

    from polisyos.scientist.orchestration.engine.protocol import NodeOutcome, NodeSpec

    revised_options = PolicyOptionSet(
        request_id=frame.request_id,
        hypothesis_options=[
            PolicyOption(
                option_id="hypothesis-b",
                title="Revised hypothesis",
                summary="Revised candidate only.",
                hypothesis_basis=True,
            )
        ],
    )
    revised_option_ref = persist_policy_option_set(store, revised_options)
    replacements = {"revision": revised_option_ref}
    legacy = PolicyOption(
        option_id="legacy",
        title="Obsolete finding",
        summary="Unverified",
        legal_basis_refs=["legacy-quote"],
    )
    for key in ("verified_options", "hypothesis_options"):
        prior = PolicyOptionSet.model_validate(
            {
                "request_id": frame.request_id,
                key: [legacy.model_copy(update={"hypothesis_basis": key == "hypothesis_options"})],
            }
        )
        prior_ref = persist_policy_option_set(store, prior)
        replacements[key] = prior_ref

    class SelectOptions:
        def __init__(self, alias, selected_ref):
            self.selected_ref = selected_ref
            self.spec = NodeSpec(
                metadata=node.spec.metadata.model_copy(
                    update={"component_id": ComponentId.parse(f"scientist.select_{alias}@1.0.0")}
                ),
                state_reads=[],
                state_writes=[
                    "policy_option_set_ref",
                    f"artifacts_index.{state_keys.ARTIFACT_POLICY_OPTION_SET_REF}",
                ],
            )

        def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
            updated = state.model_copy(deep=True)
            updated.policy_option_set_ref = self.selected_ref
            updated.artifacts_index[state_keys.ARTIFACT_POLICY_OPTION_SET_REF] = self.selected_ref
            return NodeOutcome(status="ok", state=updated)

    calls = [("original", node), ("cached", node)]
    for alias, ref in replacements.items():
        change = SelectOptions(alias, ref)
        registry.register(change)
        calls.extend([(f"select_{alias}", change), (alias, node)])

    workflow = WorkflowSpec(
        workflow_id="verified_report_currentness",
        nodes=[
            NodeInvocation(
                alias=name,
                node_id=selected_node.spec.metadata.component_id,
                depends_on=[calls[idx - 1][0]] if idx else [],
            )
            for idx, (name, selected_node) in enumerate(calls)
        ],
    )
    observed: dict[str, ExperimentState] = {}

    class Inspect:
        def on_node_complete(self, *, state: ExperimentState, alias: str, **kwargs: object) -> None:
            observed[alias] = state.model_copy(deep=True)
            # Reopening the same report must reissue validation without rebuilding.
            if alias in {"original", "cached"}:
                assert builder.call_count == persist.call_count == 1
                assert (
                    frame_loader.call_count
                    == verification_loader.call_count
                    == option_loader.call_count
                    == 1
                )

    with (
        patch.object(
            report_module,
            "load_policy_request_frame",
            wraps=report_module.load_policy_request_frame,
        ) as frame_loader,
        patch.object(
            report_module, "load_policy_option_set", wraps=report_module.load_policy_option_set
        ) as option_loader,
        patch.object(
            report_module,
            "load_source_verification_report",
            wraps=report_module.load_source_verification_report,
        ) as verification_loader,
        patch.object(
            report_module,
            "build_verified_policy_report",
            wraps=report_module.build_verified_policy_report,
        ) as builder,
        patch.object(
            report_module,
            "persist_verified_policy_report",
            wraps=report_module.persist_verified_policy_report,
        ) as persist,
    ):
        done = WorkflowExecutor(ctx, registry, checkpoint_hook=Inspect()).execute(workflow, initial)
    assert [n.status for n in done.report.nodes] == ["ok"] * len(calls), done.report.nodes
    assert [c.args[1] for c in option_loader.call_args_list] == [option_ref, *replacements.values()]
    result = observed["original"]
    validation_ref = result.artifacts_index[state_keys.ARTIFACT_VALIDATION_REPORT_REF]
    validation_report = load_validation_report(
        store, ValidationReportRef.model_validate(validation_ref.model_dump(mode="json"))
    )
    assert validation_report.phase5_basis is not None
    assert validation_report.phase5_basis.assessment == "recomputed"
    assert result.verified_policy_report_ref is not None
    original_report_ref = result.verified_policy_report_ref
    original_report = load_verified_policy_report(
        store,
        VerifiedPolicyReportRef.model_validate(original_report_ref.model_dump(mode="json")),
    )
    assert original_report.hypotheses == ["Original candidate only."]

    from polisyos.scientist.nodes.builtins.decide.decision_packet.serialization import (
        _build_document_outline,
    )
    from polisyos.scientist.nodes.builtins.decide.decision_packet_support import (
        _populate_optional_report_projections,
    )

    packet: dict[str, object] = {}
    _populate_optional_report_projections(ctx, result, packet)
    assert packet["hypotheses"] == ["Original candidate only."]
    assert packet["verified_findings"] == []
    assert packet["policy_answer"]["executive_summary"] == original_report.executive_summary
    assert packet["policy_answer"]["needs_expert_review"] is True
    assert packet["intervention_legal_basis_map"] == {"hypothesis-a": []}
    outline = {item["section_id"]: item for item in _build_document_outline(packet)}
    assert outline["policy_answer"]["section_type"] == "policy"
    assert outline["policy_answer"]["title"] == "Recommendation"

    cached = observed["cached"]
    assert cached.verified_policy_report_ref == original_report_ref
    cached_validation_ref = cached.artifacts_index[state_keys.ARTIFACT_VALIDATION_REPORT_REF]
    assert cached_validation_ref != validation_ref
    fresh = load_validation_report(
        store, ValidationReportRef.model_validate(cached_validation_ref.model_dump(mode="json"))
    ).phase5_basis
    assert fresh is not None and fresh.assessment == "recomputed"
    assert (
        fresh.invocation is not None
        and fresh.invocation != validation_report.phase5_basis.invocation
    )
    edges = {view.role: view.artifact for view in fresh.selected_inputs}
    for role, inspected in (("prior_judge_verdict_audit", result), ("judge_verdict_ref", cached)):
        judge = inspected.artifacts_index[state_keys.ARTIFACT_JUDGE_VERDICT_REF]
        assert edges[role].artifact_id == str(judge.artifact_id)
        assert edges[role].manifest_profile_sha256 == judge.manifest_profile_sha256
    rebuilt = observed["revision"]
    assert rebuilt.verified_policy_report_ref != original_report_ref
    rebuilt_report = load_verified_policy_report(
        store,
        VerifiedPolicyReportRef.model_validate(
            rebuilt.verified_policy_report_ref.model_dump(mode="json")
        ),
    )
    assert rebuilt_report.hypotheses == ["Revised candidate only."]

    for key in ("verified_options", "hypothesis_options"):
        recomputed = observed[key]
        reread = load_verified_policy_report(store, recomputed.verified_policy_report_ref)
        assert reread.policy_options == []
        assert reread.verified_findings == []
        assert reread.intervention_legal_basis_map == {}
        assert reread.needs_expert_review is True

    # A present option-set ref with correctly declared artifact identity but malformed
    # model bytes must be loaded and refused; it cannot be treated as absent or served
    # from the prior current cache.
    malformed_option_ref = store.put_json(
        {"schema_version": "1.0", "request_id": frame.request_id, "unknown": "present"},
        PutOptions(
            kind="scientist.policy_option_set",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.scientist.PolicyOptionSet", version="1.0"),
        ),
    )
    malformed = result.model_copy(deep=True)
    malformed.policy_option_set_ref = malformed_option_ref
    malformed.artifacts_index[state_keys.ARTIFACT_POLICY_OPTION_SET_REF] = malformed_option_ref
    with pytest.raises(ValidationError):
        node.execute(ctx, malformed)

    removed = result.model_copy(deep=True)
    removed.policy_option_set_ref = None
    removed.artifacts_index.pop(state_keys.ARTIFACT_POLICY_OPTION_SET_REF)
    skipped = node.execute(ctx, removed)
    assert skipped.status == "skip"
    assert skipped.state.verified_policy_report_ref is None
    assert state_keys.ARTIFACT_VERIFIED_POLICY_REPORT_REF not in skipped.state.artifacts_index


def test_verified_policy_report_uses_branch_state_for_declared_outputs(
    execution_context, minimal_state, artifact_ref_factory
):
    """Exercise branch writes with isolated producer and Phase-5 stubs."""
    request_ref = artifact_ref_factory(kind="scientist.policy_request_frame")
    option_ref = artifact_ref_factory(kind="scientist.policy_option_set")
    report_ref = artifact_ref_factory(kind="scientist.source_verification_report")
    payload_ref = artifact_ref_factory(kind="scientist.verified_policy_report")
    validation_ref = artifact_ref_factory(kind="scientist.validation_report")
    publication = Phase5PublicationResult(
        validation_report=SimpleNamespace(verdict="pass", readiness="ready", gate_failures=[]),
        validation_ref=validation_ref,
        publishable=True,
        readiness="ready",
        currentness="recomputed",
    )

    mock_payload = MagicMock()
    mock_payload.verified_findings = []
    mock_payload.needs_expert_review = False

    state = minimal_state.model_copy(deep=True)
    state.policy_request_ref = request_ref
    state.policy_option_set_ref = option_ref
    state.source_verification_report_ref = report_ref
    state.params["nested"] = {"baseline": True}
    state.params["judge_verdict"] = _passing_judge_verdict()
    observed: dict[str, tuple[str, ...]] = {}

    def _spy_branch(base_state, *, write_paths=()):
        observed["write_paths"] = tuple(write_paths)
        return real_branch_state(base_state, write_paths=write_paths)

    with (
        patch(
            "polisyos.scientist.nodes.builtins.decide.build_verified_policy_report.branch_state",
            _spy_branch,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.build_verified_policy_report.load_policy_request_frame",
            return_value=MagicMock(),
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.build_verified_policy_report.load_policy_option_set",
            return_value=PolicyOptionSet(request_id="empty"),
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.build_verified_policy_report.load_source_verification_report",
            return_value=MagicMock(),
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.build_verified_policy_report.build_verified_policy_report",
            return_value=mock_payload,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.build_verified_policy_report.persist_verified_policy_report",
            return_value=payload_ref,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.build_verified_policy_report._reissue_verified_policy_report_phase5",
            return_value=publication,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.build_verified_policy_report.enforce_phase5_publication",
            return_value=publication,
        ),
    ):
        outcome = BuildVerifiedPolicyReportNode().execute(execution_context, state)

    assert outcome.status == "ok"
    assert observed["write_paths"] == tuple(BuildVerifiedPolicyReportNode().spec.state_writes)
    assert state.params["nested"] == {"baseline": True}
    assert ARTIFACT_VERIFIED_POLICY_REPORT_REF not in state.artifacts_index
    assert outcome.state.verified_policy_report_ref == payload_ref
