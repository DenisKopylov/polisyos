from __future__ import annotations

import importlib
import logging
import os
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import NoReturn
from unittest.mock import patch

import pytest

from polisyos.core.artifacts import ensure_ir_artifact_store as _ensure_ir_artifact_store
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef, InputRef, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import from_canonical_bytes
from polisyos.ir.analytics.decision_layer import (
    SocialWeightManifestArtifact,
    build_optimization_ambiguity_certificate,
    persist_optimization_ambiguity_certificate,
    persist_social_weight_manifest,
)
from polisyos.ir.analytics.welfare import (
    GEUncertaintyBundle,
    GEUncertaintyRepresentation,
    WelfareBundle,
    WelfareIntervalSemantics,
    WelfareMethod,
    WelfareStatus,
    persist_ge_uncertainty_bundle,
    persist_welfare_bundle,
)
from polisyos.ir.governance.policy_spec import InterventionSpec, ParameterSpec, PolicySpec
from polisyos.ir.governance.problem_frame import (
    ConstraintSpec,
    ConstraintType,
    ObjectiveSpec,
    ProblemDomain,
    ProblemFrame,
)
from polisyos.ir.kernel.values import MoneyValue
from polisyos.ir.model_layer.model_spec import AssumptionSpec, AssumptionType, ModelSpec
from polisyos.ir.model_layer.types import OptimizationDirection, SelectorOperator
from polisyos.ir.registry.refs import ArtifactRefModel
from polisyos.ir.trinity import TrinityBundle
from polisyos.scientist.evidence.claims.head_index import (
    ClaimLedgerOwnerPort,
    build_default_claim_ledger_owner,
)
from polisyos.scientist.governance.backtest_matrix import BacktestKind, BacktestMatrixResult
from polisyos.scientist.governance.calibration_leaderboard import (
    CalibrationLeaderboardEntry,
    CalibrationLeaderboardMetrics,
)
from polisyos.scientist.governance.calibration_validation import (
    CalibrationValidationBundle,
    persist_calibration_validation_bundle,
)
from polisyos.scientist.governance.stress_scenarios import StressScenarioKind, StressScenarioResult
from polisyos.scientist.methods.search import (
    ActionableSideInformation,
    persist_actionable_side_information,
)
from polisyos.scientist.methods.search.funnel.orchestrator import FunnelOutcome
from polisyos.scientist.methods.search.funnel.types import FunnelStageResult, UncertaintyEnvelope
from polisyos.scientist.methods.search.readiness import DecisionReadiness, DecisionReadinessContract
from polisyos.scientist.nodes.builtins.decide.build_decision_packet import BuildDecisionPacketNode
from polisyos.scientist.nodes.builtins.decide.build_policy_output_bundle import (
    BuildPolicyOutputBundleNode,
    _dedupe_artifact_refs,
    _resolve_candidate,
)
from polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search import (
    _persist_frontier_report,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_CALIBRATION_VALIDATION_BUNDLE_REF,
    ARTIFACT_CAUSAL_ENVELOPE_REF,
    ARTIFACT_CLAIMS_REF,
    ARTIFACT_DISTRIBUTIONAL_REPORT_REF,
    ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF,
    ARTIFACT_POLICY_BRIEF_REF,
    ARTIFACT_POLICY_FRONTIER_REPORT_REF,
    ARTIFACT_POLICY_OUTPUT_BUNDLE_REF,
    ARTIFACT_VALIDATION_REPORT_REF,
    ARTIFACT_WELFARE_BUNDLE_REF,
    INPUT_DATA_SNAPSHOT_REF,
    INPUT_REGISTRY_BUNDLE_REF,
    INPUT_TRINITY_BUNDLE_REF,
)
from polisyos.scientist.orchestration.engine.context import (
    ClaimCapableExecutionContext,
    ExecutionContext,
)
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.state_branching import (
    branch_state as real_branch_state,
)
from polisyos.scientist.policy_design.objectives import (
    ConstraintStatus,
    ObjectiveChannelValue,
    ObjectiveDirection,
    ObjectiveKind,
    PolicyEvaluationVector,
)
from polisyos.scientist.policy_design.output import (
    PolicyArtifactBuilder,
    PolicyArtifactBuildInput,
    PolicyBrief,
    TranslatorComplianceDiagnosticReport,
    load_champion_policy_dossier,
    load_policy_artifact_bundle,
    load_policy_frontier_report,
    load_replayable_audit_bundle,
)
from polisyos.scientist.policy_design.schema import PolicyCandidateSchema, TargetPopulationSpec
from polisyos.scientist.policy_design.translator import TranslatorComplianceResult


def test_policy_output_ref_deduplication_keeps_distinct_selected_views() -> None:
    artifact_id = ArtifactID.model_validate("sha256:" + "a" * 64)
    default_ref = ArtifactRef(
        artifact_id=artifact_id,
        kind="scientist.side_information",
        media_type="application/json",
    )
    selected_a = default_ref.model_copy(update={"manifest_profile_sha256": "sha256:" + "b" * 64})
    selected_b = default_ref.model_copy(update={"manifest_profile_sha256": "sha256:" + "c" * 64})

    assert _dedupe_artifact_refs([default_ref, selected_a, selected_b, selected_a]) == [
        default_ref,
        selected_a,
        selected_b,
    ]


def _claim_capable_context(ctx: ExecutionContext) -> ClaimCapableExecutionContext:
    """Appoint the real Claim owner port only for positive policy-output cases."""

    return ClaimCapableExecutionContext(
        store=ctx.store,
        run=ctx.run,
        logger=ctx.logger,
        tracer=ctx.tracer,
        metrics=ctx.metrics,
        audit=ctx.audit,
        depth=ctx.depth,
        fabric=ctx.fabric,
        foundry=ctx.foundry,
        scholar=ctx.scholar,
        lex=ctx.lex,
        memory=ctx.memory,
        claim_ledger_owner=build_default_claim_ledger_owner(store=ctx.store),
    )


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


def _bundle() -> TrinityBundle:
    return TrinityBundle(
        problem_frame=ProblemFrame(
            problem_id="problem_policy",
            domain=ProblemDomain.FISCAL,
            objectives=[
                ObjectiveSpec(
                    objective_id="welfare",
                    metric_id="welfare_metric",
                    direction=OptimizationDirection.MAXIMIZE,
                )
            ],
            hard_constraints=[
                ConstraintSpec(
                    constraint_id="budget_cap",
                    constraint_type=ConstraintType.HARD,
                    value=MoneyValue(amount=Decimal("100"), currency="USD"),
                    operator="<=",
                    notes=["budget ceiling"],
                )
            ],
        ),
        policy_spec=PolicySpec(
            policy_id="policy_policy",
            interventions=[
                InterventionSpec(
                    intervention_id="tax_cut",
                    kind="tax_policy",
                    target={
                        "kind": "predicate",
                        "field": "id",
                        "operator": SelectorOperator.EQUALS,
                        "value": "all",
                    },
                    schedule={"start_step": 0, "duration_steps": 2},
                    params={"rate": Decimal("0.1")},
                )
            ],
            parameters=[
                ParameterSpec(
                    param_id="tax_rate",
                    intervention_id="tax_cut",
                    param_path="rate",
                    default_value=Decimal("0.1"),
                )
            ],
        ),
        model_spec=ModelSpec(
            model_id="model_policy",
            data_snapshot_ref="sha256:" + "1" * 64,
            assumptions=[
                AssumptionSpec(
                    assumption_id="elasticity",
                    assumption_type=AssumptionType.PARAMETRIC,
                    description="Elasticity remains stable in the policy horizon.",
                )
            ],
        ),
    )


def test_policy_output_candidate_resolution_refuses_foreign_trinity_schema(tmp_path) -> None:
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.scientist.orchestration.engine.context import ExecutionContext
    from polisyos.scientist.orchestration.engine.state import ExperimentState

    store = FileSystemCAS(tmp_path)
    registry_bundle = build_default_registry_bundle(store).bundle_ref
    run = RunContext.start(
        store=store,
        registry_bundle=registry_bundle,
        run_id="R_policy_candidate_schema",
    )
    ctx = ExecutionContext(
        store=store,
        run=run,
        logger=logging.getLogger("test.policy-output.schema"),
    )
    from polisyos.ir.trinity.loaders import persist_trinity_bundle_artifact

    valid_ref = persist_trinity_bundle_artifact(_ensure_ir_artifact_store(store), _bundle())
    foreign_schema_ref = store.put_json(
        _bundle(),
        PutOptions(
            kind=TrinityBundle.ARTIFACT_KIND,
            media_type=TrinityBundle.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=TrinityBundle.ARTIFACT_SCHEMA_NAME, version="9.0"),
        ),
        return_selected_profile=True,
    )

    valid_candidate, selected_ref = _resolve_candidate(
        ctx,
        ExperimentState(
            run_id="R_policy_candidate_schema",
            inputs={INPUT_TRINITY_BUNDLE_REF: valid_ref},
            params={"policy_candidate_id": "policy_schema_candidate"},
        ),
    )
    assert valid_candidate is not None
    assert str(selected_ref.artifact_id) == str(valid_ref.artifact_id)
    assert selected_ref.manifest_profile_sha256 == valid_ref.manifest_profile_sha256
    with pytest.raises(ValueError, match="does not match its IR owner"):
        _resolve_candidate(
            ctx,
            ExperimentState(
                run_id="R_policy_candidate_schema",
                inputs={INPUT_TRINITY_BUNDLE_REF: foreign_schema_ref},
                params={"policy_candidate_id": "policy_schema_candidate"},
            ),
        )


def test_candidate_source_recomputes_from_owner_attempt_after_generic_selection_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later caller event cannot relabel the exact input that selected the candidate."""
    import logging
    from dataclasses import replace

    from polisyos.core.artifacts.manifest import InputRef
    from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.core.trace.record import TraceRecord
    from polisyos.scientist.nodes.builtins.decide.build_policy_output_bundle import (
        _candidate_source_pointer,
        _resolve_candidate,
    )
    from polisyos.scientist.orchestration.engine.async_executor import AsyncWorkflowExecutor
    from polisyos.scientist.orchestration.engine.context import (
        ExecutionContext,
        _EngineInvocationBinding,
    )
    from polisyos.scientist.orchestration.engine.executor import WorkflowExecutor
    from polisyos.scientist.orchestration.engine.protocol import NodeOutcome, NodeSpec
    from polisyos.scientist.orchestration.engine.registry import NodeRegistry
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec
    from polisyos.scientist.policy_design.phase3 import (
        _resolve_candidate as _resolve_phase3_candidate,
    )
    from polisyos.scientist.policy_design.schema import persist_policy_candidate_schema

    store = FileSystemCAS(tmp_path)
    registry_bundle_ref = build_default_registry_bundle(
        store,
        return_selected_profile=True,
    ).bundle_ref
    candidate_a = _candidate().model_copy(update={"candidate_id": "candidate_a"})
    candidate_b = _candidate().model_copy(update={"candidate_id": "candidate_b"})
    ref_a = persist_policy_candidate_schema(store, candidate_a, return_selected_profile=True)
    ref_b = persist_policy_candidate_schema(store, candidate_b, return_selected_profile=True)
    anchor_a = store.put_json(
        {"anchor": "a"},
        PutOptions(kind="test.candidate_anchor", media_type="application/json"),
    )
    ref_a_same_content_other_profile = persist_policy_candidate_schema(
        store,
        candidate_a,
        inputs=[InputRef(artifact_id=anchor_a.artifact_id, role="candidate_basis")],
        return_selected_profile=True,
    )
    assert ref_a_same_content_other_profile.artifact_id == ref_a.artifact_id
    assert ref_a_same_content_other_profile.manifest_profile_sha256 != ref_a.manifest_profile_sha256
    component_id = ComponentId.parse("scientist.node_candidate_origin_probe@1.0.0")
    selections: list[tuple[str | None, ArtifactRef | None, str | None]] = []
    phase3_selections: list[str | None] = []

    class CandidateOriginProbeNode:
        def __init__(self, forged_ref: ArtifactRef) -> None:
            self.forged_ref = forged_ref
            self._spec = NodeSpec(
                metadata=ComponentMetadata(
                    component_id=component_id,
                    kind=ComponentKind.SCIENTIST_NODE,
                    abi_targets={"world_abi": "1.x"},
                    display_name="Candidate Origin Probe",
                    description="Resolves one candidate from the current invocation input.",
                    capabilities=Capability.SCIENTIST_NODE,
                )
            )

        @property
        def spec(self) -> NodeSpec:
            return self._spec

        def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
            candidate, selected_ref = _resolve_candidate(ctx, state)
            phase3_candidate = _resolve_phase3_candidate(ctx, state)
            phase3_selections.append(
                phase3_candidate.candidate_id if phase3_candidate is not None else None
            )
            selections.append(
                (
                    candidate.candidate_id if candidate is not None else None,
                    selected_ref,
                    _candidate_source_pointer(state),
                )
            )
            # Caller-owned labels can claim an inline branch with the same candidate bytes,
            # then append a cross-candidate selection. Neither event is an owner basis.
            ctx.run.emit(
                "runtime.parameters",
                "RUNTIME_PARAMETER_SELECTED_PARAMS_POLICY_CANDIDATE_SCHEMA",
                outputs=[selected_ref] if selected_ref is not None else None,
            )
            ctx.run.emit(
                "runtime.parameters",
                "RUNTIME_PARAMETER_SELECTED",
                outputs=[self.forged_ref],
            )
            return NodeOutcome(status="ok", state=state)

    for index, (selected_ref, expected_candidate_id, forged_ref) in enumerate(
        (
            (ref_a, "candidate_a", ref_b),
            (ref_b, "candidate_b", ref_a),
            (ref_a, "candidate_a", ref_a_same_content_other_profile),
        ),
        start=1,
    ):
        run_id = f"R_candidate_origin_{index}"
        run = RunContext.start(
            store=store,
            registry_bundle=registry_bundle_ref,
            run_id=run_id,
        )
        ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger(run_id))
        node = CandidateOriginProbeNode(forged_ref)
        registry = NodeRegistry()
        registry.register(node)
        workflow = WorkflowSpec(
            workflow_id="candidate_origin_probe",
            nodes=[NodeInvocation(alias="resolve", node_id=component_id)],
        )
        state = ExperimentState(
            run_id=run_id,
            params={"policy_candidate_ref": selected_ref.model_dump(mode="json")},
        )

        if index != 2:
            WorkflowExecutor(ctx, registry).execute(workflow, state)
        else:
            import asyncio

            asyncio.run(AsyncWorkflowExecutor(ctx, registry).execute(workflow, state))
        attempts = run.read_runtime_invocation_attempts()
        matching = [attempt for attempt in attempts if attempt.basis.node_alias == "resolve"]
        assert len(matching) == 1
        attempt = matching[0]
        assert attempt.outcome is not None and attempt.outcome.status == "ok"
        assert selections[-1] == (
            expected_candidate_id,
            selected_ref,
            "/params/policy_candidate_ref",
        )
        assert phase3_selections[-1] == expected_candidate_id

        # Fresh CAS and trace reads reconstruct the source from the owner-linked basis.
        source_state = ExperimentState.model_validate_json(
            store.get_bytes(attempt.basis.input_state_ref)
        )
        fresh_ctx = ExecutionContext(
            store=store,
            run=run,
            logger=logging.getLogger(f"{run_id}.fresh"),
            _engine_invocation=_EngineInvocationBinding(
                run_id=run_id,
                attempt_id=attempt.basis.attempt_id,
                basis_ref=attempt.basis_ref,
                require_successful_completion=True,
            ),
        )
        fresh_candidate, fresh_ref = _resolve_candidate(fresh_ctx, source_state)
        assert fresh_candidate is not None
        assert (fresh_candidate.candidate_id, fresh_ref) == (expected_candidate_id, selected_ref)
        fresh_phase3_candidate = _resolve_phase3_candidate(fresh_ctx, source_state)
        assert fresh_phase3_candidate is not None
        assert fresh_phase3_candidate.candidate_id == expected_candidate_id
        assert _candidate_source_pointer(source_state) == "/params/policy_candidate_ref"
        legacy_candidate, legacy_ref = _resolve_candidate(
            ExecutionContext(store=store, run=run, logger=logging.getLogger(f"{run_id}.legacy")),
            source_state,
        )
        assert legacy_candidate is not None
        assert (legacy_candidate.candidate_id, legacy_ref) == (expected_candidate_id, selected_ref)
        fake_ctx = ExecutionContext(
            store=store,
            run=run,
            logger=logging.getLogger(f"{run_id}.fake"),
            _engine_invocation=_EngineInvocationBinding(
                run_id=run_id,
                attempt_id=attempt.basis.attempt_id,
                basis_ref=forged_ref,
            ),
        )
        with pytest.raises(ValueError, match="runtime_candidate_invocation_basis_not_owner_linked"):
            _resolve_candidate(fake_ctx, source_state)
        changed_source_state = source_state.model_copy(
            update={
                "params": {
                    **source_state.params,
                    "policy_candidate_ref": forged_ref.model_dump(mode="json"),
                }
            }
        )
        with pytest.raises(ValueError, match="runtime_candidate_input_state_basis_mismatch"):
            _resolve_candidate(fresh_ctx, changed_source_state)
        with pytest.raises(ValueError, match="runtime_candidate_input_state_basis_mismatch"):
            _resolve_phase3_candidate(fresh_ctx, changed_source_state)

        failed_attempt = replace(
            attempt,
            outcome=attempt.outcome.model_copy(update={"status": "fail"}),
        )
        failed_ctx = ExecutionContext(
            store=store,
            run=run,
            logger=logging.getLogger(f"{run_id}.failed"),
            _engine_invocation=_EngineInvocationBinding(
                run_id=run_id,
                attempt_id=attempt.basis.attempt_id,
                basis_ref=attempt.basis_ref,
                require_successful_completion=True,
            ),
        )
        with monkeypatch.context() as status_probe:
            status_probe.setattr(
                RunContext,
                "read_runtime_invocation_attempts",
                lambda _run, exact=failed_attempt: [exact],
            )
            with pytest.raises(ValueError, match="runtime_candidate_invocation_not_successful"):
                _resolve_phase3_candidate(failed_ctx, source_state)

        trace_path = run.trace_path
        assert trace_path is not None
        trace_records = [
            TraceRecord.model_validate_json(line)
            for line in trace_path.read_bytes().splitlines()
            if line.strip()
        ]
        selection_events = [
            record for record in trace_records if record.event == "RUNTIME_PARAMETER_SELECTED"
        ]
        assert selection_events[-1].refs.outputs == [forged_ref]
        inline_labeled_events = [
            record
            for record in trace_records
            if record.event == "RUNTIME_PARAMETER_SELECTED_PARAMS_POLICY_CANDIDATE_SCHEMA"
        ]
        assert inline_labeled_events[-1].refs.outputs == [selected_ref]
        assert {record.event for record in trace_records}.issuperset(
            {
                "RUNTIME_PARAMETER_SELECTED_PARAMS_POLICY_CANDIDATE_SCHEMA",
                "RUNTIME_PARAMETER_SELECTED",
            }
        )

        # Removing the owner-recomputed attempt while preserving both trace labels
        # must make the fresh consumer refuse rather than fall back to marker order.
        with monkeypatch.context() as removal_probe:
            removal_probe.setattr(RunContext, "read_runtime_invocation_attempts", lambda _run: [])
            with pytest.raises(
                ValueError,
                match="runtime_candidate_invocation_basis_not_owner_linked",
            ):
                _resolve_candidate(fresh_ctx, source_state)
            with pytest.raises(
                ValueError,
                match="runtime_candidate_invocation_basis_not_owner_linked",
            ):
                _resolve_phase3_candidate(fresh_ctx, source_state)


def _candidate() -> PolicyCandidateSchema:
    return PolicyCandidateSchema.from_trinity_bundle(
        _bundle(),
        candidate_id="candidate_policy",
        metadata={"policy_family": "core_family", "evidence_depth": "replicated"},
    ).model_copy(
        update={
            "target_population": TargetPopulationSpec(
                population_id="population_policy",
                description="General population",
                geography="national",
            )
        }
    )


def test_candidate_source_input_comparison_uses_persisted_json_and_id_presence() -> None:
    """Typed candidate inputs round-trip exactly; explicit-null IDs stay distinct."""
    from polisyos.core.canon import CanonSpec, to_canonical_bytes
    from polisyos.scientist.nodes.builtins.state_keys import INPUT_TRINITY_BUNDLE_REF
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.policy_design.phase3 import _candidate_source_inputs_equal

    candidate = _candidate()

    def contains_none(value: object) -> bool:
        if value is None:
            return True
        if isinstance(value, dict):
            return any(contains_none(key) or contains_none(item) for key, item in value.items())
        if isinstance(value, (list, tuple)):
            return any(contains_none(item) for item in value)
        return False

    assert contains_none(candidate.model_dump())
    candidate_state = ExperimentState(run_id="R_candidate_source_json_boundary")
    candidate_state.params["policy_candidate_schema"] = candidate
    persisted_basis = ExperimentState.model_validate(
        from_canonical_bytes(
            to_canonical_bytes(candidate_state.model_dump(), CanonSpec(forbid_floats=False))
        )
    )
    assert _candidate_source_inputs_equal(candidate_state, persisted_basis)
    persisted_candidate = PolicyCandidateSchema.model_validate(
        persisted_basis.params["policy_candidate_schema"]
    )
    assert persisted_candidate.candidate_hash() == candidate.candidate_hash()

    changed_candidate_state = ExperimentState(run_id=candidate_state.run_id)
    changed_candidate_state.params["policy_candidate_schema"] = _candidate().model_copy(
        update={"candidate_id": "different_candidate"}
    )
    assert not _candidate_source_inputs_equal(changed_candidate_state, persisted_basis)

    trinity_ref = ArtifactRef(
        artifact_id=ArtifactID.model_validate("sha256:" + "d" * 64),
        kind="ir.trinity_bundle",
        media_type="application/json",
    )
    missing_id = ExperimentState(
        run_id="R_candidate_source_id_presence",
        inputs={INPUT_TRINITY_BUNDLE_REF: trinity_ref},
    )
    explicit_null_id = ExperimentState(
        run_id=missing_id.run_id,
        inputs={INPUT_TRINITY_BUNDLE_REF: trinity_ref},
        params={"policy_candidate_id": None},
    )
    assert not _candidate_source_inputs_equal(explicit_null_id, missing_id)
    assert _candidate_source_inputs_equal(explicit_null_id, explicit_null_id.model_copy(deep=True))

    malformed_values = (
        {1: "integer-key", "1": "string-key"},
        {"value": float("nan")},
        {"value": object()},
    )
    for malformed in malformed_values:
        malformed_state = ExperimentState(run_id="R_candidate_source_malformed")
        malformed_state.params["policy_candidate_schema"] = malformed
        assert not _candidate_source_inputs_equal(
            malformed_state,
            malformed_state.model_copy(deep=True),
        )


def _evaluation_vector(candidate: PolicyCandidateSchema) -> PolicyEvaluationVector:
    return PolicyEvaluationVector(
        candidate_id=candidate.candidate_id,
        primary={
            "policy_value": ObjectiveChannelValue(
                name="policy_value",
                kind=ObjectiveKind.PRIMARY,
                value=1.2,
                direction=ObjectiveDirection.MAXIMIZE,
                expected_unit="fixture-score-unit",
            )
        },
        hard_constraints={
            "policy_budget_constraint": ObjectiveChannelValue(
                name="policy_budget_constraint",
                kind=ObjectiveKind.HARD_CONSTRAINT,
                value=0.95,
                direction=ObjectiveDirection.MINIMIZE,
                threshold=1.0,
                status=ConstraintStatus.NEAR_BINDING,
            )
        },
        feasible=True,
        metadata={"candidate_hash": candidate.candidate_hash()},
    )


def _hierarchical_search_result_with_unknown(
    known: PolicyCandidateSchema,
    unknown: PolicyCandidateSchema,
) -> SimpleNamespace:
    """Build owner-shaped hierarchy output with one bound score and one missing score."""
    from polisyos.scientist.methods.search.objective import ObjectiveScoreStatus

    known_id = "known"
    unknown_id = "unknown"
    evaluation = _evaluation_vector(known)
    runtime_binding = {
        "evaluation_attempt_id": "run-local-frontier-known-attempt",
        "requested_draw_count": None,
        "requested_draw_source": "unavailable",
        "effective_estimation_config_sha256": None,
    }
    simulation_results = {
        "objective_channels": {
            channel.name: channel.value for channel in evaluation.all_channels().values()
        },
        "metric_units": {
            f"channel:primary:{name}": channel.expected_unit
            for name, channel in evaluation.primary.items()
            if channel.expected_unit is not None
        },
        "feasible": evaluation.feasible,
        "blocking_reasons": list(evaluation.blocking_reasons),
        "bootstrap": runtime_binding,
    }
    evaluation = evaluation.with_runtime_score_assessment(
        runtime_binding
    ).with_score_source_results(simulation_results)
    objective_value, score_status = evaluation.legacy_scalar_proxy_for_search(simulation_results)
    if score_status is not ObjectiveScoreStatus.AVAILABLE or objective_value is None:
        raise AssertionError("known candidate fixture must carry a bound available score")

    def _history(
        candidate: PolicyCandidateSchema,
        objective: PolicyEvaluationVector | None,
        *,
        score: float | None,
        status: ObjectiveScoreStatus,
        source: dict[str, object] | None,
    ):
        stage_b_result = (
            {
                "status": "ok",
                "simulation_results": source,
                "policy_evaluation": objective.model_dump(mode="json"),
            }
            if objective is not None and source is not None
            else {"status": "not_evaluated"}
        )
        return SimpleNamespace(
            history=[
                SimpleNamespace(
                    candidate=candidate.model_dump(mode="json"),
                    best_candidate=None,
                    policy_evaluation=objective,
                    objective_value=score,
                    score_status=status,
                    score_assessment=(
                        objective.score_assessment if objective is not None else None
                    ),
                    is_promising=objective is not None and objective.feasible,
                    stage_b_result=stage_b_result,
                )
            ]
        )

    return SimpleNamespace(
        state=SimpleNamespace(
            structure_candidates=[
                SimpleNamespace(structure_id=known_id, candidate=known, accepted=True),
                SimpleNamespace(structure_id=unknown_id, candidate=unknown, accepted=True),
            ],
            parameter_search_results={
                known_id: _history(
                    known,
                    evaluation,
                    score=objective_value,
                    status=score_status,
                    source=simulation_results,
                ),
                unknown_id: _history(
                    unknown,
                    None,
                    score=None,
                    status=ObjectiveScoreStatus.NOT_ESTABLISHED,
                    source=None,
                ),
            },
        ),
        pareto_projection=None,
    )


def _readiness_contract() -> DecisionReadinessContract:
    return DecisionReadinessContract(
        readiness_level=DecisionReadiness.RECOMMENDATION_READY,
        required_judges_passed=["structural"],
        required_uncertainty_bounds={},
        mandatory_human_gate=False,
        assumptions_must_be_surfaced=["Elasticity remains stable in the policy horizon."],
        expiry_conditions=["freshness_violation"],
        evidence_depth_required="replicated",
    )


def _policy_brief() -> PolicyBrief:
    return PolicyBrief(
        title="Policy brief for candidate_policy",
        executive_summary="Candidate improves welfare while keeping the budget constraint near binding.",
        readiness_level=DecisionReadiness.RECOMMENDATION_READY.value,
        surfaced_assumptions=["Elasticity remains stable in the policy horizon."],
        subgroup_harms=["Low income"],
        hard_constraint_notes=["policy_budget_constraint"],
    )


def _translator_compliance() -> TranslatorComplianceResult:
    return TranslatorComplianceResult(passed=True, findings=[])


def _phase3_ready_refs(cas_store) -> tuple[ArtifactRef, ArtifactRef]:
    matrix_ref = cas_store.put_json(
        {"matrix": [[1]]},
        PutOptions(kind="ir.welfare_multiplier_matrix", media_type="application/json"),
    )
    social_weight_ref = persist_social_weight_manifest(
        _ensure_ir_artifact_store(cas_store),
        SocialWeightManifestArtifact(
            manifest_ref="swr://policy.welfare/test@1.0.0#phase3",
            method_fqn="policy.welfare.state_dependent_inverse_social_weights@1.0.0",
            normalization="mean_one",
            income_grid=(0.0, 1.0),
            weights_on_grid=(1.0, 1.0),
            state_keys=("income",),
            manifest_payload={
                "ref": "swr://policy.welfare/test@1.0.0#phase3",
                "income_grid": [0.0, 1.0],
                "weights_on_grid": [1.0, 1.0],
            },
        ),
    )
    ge_ref = persist_ge_uncertainty_bundle(
        _ensure_ir_artifact_store(cas_store),
        GEUncertaintyBundle(
            model_class="linearized_ge_io",
            representation=GEUncertaintyRepresentation.MULTIPLIER_INTERVALS,
            multiplier_shape=(1, 1),
            point_multiplier_ref=ArtifactRefModel.model_validate(
                matrix_ref.model_dump(mode="json")
            ),
            lower_multiplier_ref=ArtifactRefModel.model_validate(
                matrix_ref.model_dump(mode="json")
            ),
            upper_multiplier_ref=ArtifactRefModel.model_validate(
                matrix_ref.model_dump(mode="json")
            ),
        ),
    )
    welfare_ref = persist_welfare_bundle(
        _ensure_ir_artifact_store(cas_store),
        WelfareBundle(
            welfare_measure="net_social_welfare",
            model_class="linearized_ge_io",
            ge_multiplier_semantics="leontief_inverse",
            social_weight_ref=social_weight_ref,
            ge_uncertainty_ref=ge_ref,
            point_estimate=1.0,
            credible_interval=(0.9, 1.1),
            robust_interval=(0.8, 1.2),
            interval_semantics=WelfareIntervalSemantics.MIXED_NESTED,
            method_used=WelfareMethod.MIXED_NESTED,
            status=WelfareStatus.OK,
        ),
    )
    ambiguity_ref = persist_optimization_ambiguity_certificate(
        _ensure_ir_artifact_store(cas_store),
        build_optimization_ambiguity_certificate(
            {"mode": "not_applicable", "note": "deterministic path"},
            mode="not_applicable",
            source_kind="test",
            overall_status="pass",
            note="deterministic path",
        ),
    )
    # These owner helpers return IR refs. Normalize them at the ExperimentState boundary,
    # whose artifact indexes carry core ArtifactRef values.
    return (
        ArtifactRef.model_validate(welfare_ref.model_dump(mode="json"), strict=True),
        ArtifactRef.model_validate(ambiguity_ref.model_dump(mode="json"), strict=True),
    )


def _persist_bound_policy_backtest_matrix(
    cas_store: FileSystemCAS,
    tmp_path: Path,
    candidate_ref: ArtifactRef,
) -> tuple[BacktestMatrixResult, InputRef]:
    """Persist a real source-bound matrix for calibration readout coverage."""
    from polisyos.ir.observation.bundles import BacktestPlanBundle, ContractCompatibilityTarget
    from polisyos.scientist.governance.backtest_matrix import BacktestMatrixRunner
    from polisyos.scientist.methods.backtesting.plan import (
        HistoricalValidationPlan,
        PredictionSource,
    )

    candidate_profile = candidate_ref.manifest_profile_sha256
    assert candidate_profile is not None
    candidate_input = InputRef(
        artifact_id=candidate_ref.artifact_id,
        role="candidate",
        manifest_profile_sha256=candidate_profile,
    )
    historical_path = tmp_path / "policy-calibration-history.json"
    historical_path.write_text('{"metric":[1.0,1.0]}', encoding="utf-8")
    plan = HistoricalValidationPlan(
        plan_id="policy-calibration-history",
        historical_data_path=str(historical_path),
        intervention_step=1,
        ground_truth_outcomes={"metric": [1.0]},
        target_metrics=["metric"],
        prediction_source=PredictionSource.PROVIDED,
        predicted_outcomes={"metric": [1.0]},
    )
    plan_bundle = BacktestPlanBundle(
        contract_target=ContractCompatibilityTarget(
            contract_id="policy_calibration_fixture",
            contract_fqn="polisyos.tests.BacktestPlanBundle",
        ),
        required_fields=["metric"],
        plans=[plan.model_dump(mode="json")],
    )
    matrix = BacktestMatrixRunner(cas_store).run(
        dict.fromkeys(BacktestKind, plan_bundle),
        report_id="BTM_policy",
        inputs=[candidate_input],
    )
    assert matrix.backtest_report_ref is not None
    assert matrix.backtest_report_ref.manifest_profile_sha256 is not None
    return matrix, candidate_input


def test_build_policy_output_bundle_skips_outside_policy_mode(
    execution_context: ExecutionContext, minimal_state: ExperimentState
) -> None:
    outcome = BuildPolicyOutputBundleNode().execute(execution_context, minimal_state)
    assert outcome.status == "skip"


def test_build_policy_output_bundle_writes_refs(
    execution_context: ExecutionContext,
    minimal_state: ExperimentState,
    cas_store: FileSystemCAS,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate = _candidate()
    welfare_ref, ambiguity_ref = _phase3_ready_refs(cas_store)
    state = minimal_state.model_copy(deep=True)
    from polisyos.scientist.methods.autotune.models import PromotionDecision
    from polisyos.scientist.methods.search.judge_stack import JudgeVerdict, PolicyPromotionResult
    from polisyos.scientist.nodes.builtins.state_keys import ARTIFACT_POLICY_FRONTIER_REPORT_REF
    from polisyos.scientist.policy_design.output import (
        load_governance_gate_packet,
        load_policy_brief,
    )

    stale_result = PolicyPromotionResult(
        judge_verdict=JudgeVerdict.model_validate(_passing_judge_verdict()),
        readiness_contract=_readiness_contract(),
        promotion_decision=PromotionDecision(
            loop_id="stale-bundle",
            promoted=True,
            reason="caller supplied",
        ),
    )
    stale_brief = _policy_brief().model_copy(update={"title": "stale caller promotion brief"})
    state.params.update(
        {
            "workflow_id": "scientist_policy_design",
            "policy_mode": True,
            "policy_promotion_result": stale_result.model_dump(mode="json"),
            "policy_promotion_projection_status": {
                "status": "available",
                "authority_status": "verified",
                "owner_receipt_ref": {"artifact_id": "caller-controlled"},
            },
            "policy_candidate_schema": candidate.model_dump(mode="json"),
            "policy_evaluation": _evaluation_vector(candidate).model_dump(mode="json"),
            "decision_readiness_contract": _readiness_contract().model_dump(mode="json"),
            "policy_brief": stale_brief.model_dump(mode="json"),
            "translator_compliance": _translator_compliance().model_dump(mode="json"),
            "judge_verdict": _passing_judge_verdict(),
        }
    )
    state.artifacts_index[ARTIFACT_WELFARE_BUNDLE_REF] = welfare_ref
    state.artifacts_index[ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF] = ambiguity_ref
    state.artifacts_index[ARTIFACT_POLICY_FRONTIER_REPORT_REF] = welfare_ref

    ownerless = BuildPolicyOutputBundleNode().execute(execution_context, state)
    assert ownerless.status == "fail"
    assert ownerless.error is not None
    assert ownerless.error.code == "claim_ledger_owner_not_established"

    mutant = os.environ.get("POLISYOS_B111_FALLBACK_MUTANT")
    if mutant not in (None, "membership"):
        raise ValueError(f"Unsupported B111 fallback mutant: {mutant}")
    if mutant == "membership":
        build_frontier_report = PolicyArtifactBuilder._build_frontier_report

        def _without_fallback_membership(builder, build_input):
            report = build_frontier_report(builder, build_input)
            if (
                build_input.pareto_snapshot is None
                and build_input.run_local_frontier_report_ref is None
            ):
                assert report.schema_version == "3.1"
                assert report.source_feasible_candidate_hashes == ()
                limited = report.view_projections["global_feasible"]
                assert limited.assessment.status == "basis_limited"
                assert limited.assessment.basis_scope.scope == "not_established"
                payload = report.model_dump(mode="python")
                payload["view_membership"] = {}
                return type(report).model_validate(payload)
            return report

        monkeypatch.setattr(
            PolicyArtifactBuilder,
            "_build_frontier_report",
            _without_fallback_membership,
        )

    outcome = BuildPolicyOutputBundleNode().execute(
        _claim_capable_context(execution_context), state
    )

    assert outcome.status == "ok", outcome.error
    assert ARTIFACT_POLICY_OUTPUT_BUNDLE_REF in outcome.state.artifacts_index
    assert ARTIFACT_CLAIMS_REF in outcome.state.artifacts_index
    assert ARTIFACT_POLICY_BRIEF_REF in outcome.state.artifacts_index
    assert ARTIFACT_VALIDATION_REPORT_REF not in outcome.state.artifacts_index
    assert any(
        event.code == "policy_output_bundle.candidate_only_not_published"
        and event.attrs["publication_authorization"] == "not_established"
        for event in outcome.events
    )
    bundle = load_policy_artifact_bundle(
        cas_store,
        outcome.state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF],
    )
    assert bundle.policy_brief_ref is not None
    assert "promotion_result" not in bundle.model_dump(mode="json")
    assert bundle.metadata["judge_composite_decision"] is None
    audit = load_replayable_audit_bundle(cas_store, bundle.replayable_audit_bundle_ref)
    assert all(
        key not in audit.runtime_params_snapshot
        for key in (
            "policy_promotion_result",
            "judge_verdict",
            "decision_readiness_contract",
            "promotion_decision",
            "policy_promotion_projection_status",
            "policy_brief",
            "translator_compliance",
        )
    )
    assert ARTIFACT_POLICY_FRONTIER_REPORT_REF not in audit.runtime_artifacts_index
    brief = load_policy_brief(cas_store, bundle.policy_brief_ref)
    assert brief.title != stale_brief.title
    governance = load_governance_gate_packet(cas_store, bundle.governance_gate_packet_ref)
    assert governance.judge_composite_decision == "not_assessed"
    assert governance.readiness_level == "research_artifact"
    assert governance.translator_compliance_passed is None
    assert state.params["policy_promotion_result"] == stale_result.model_dump(mode="json")
    assert bundle.claims_ref == outcome.state.artifacts_index[ARTIFACT_CLAIMS_REF]
    assert bundle.welfare_bundle_ref is not None
    assert bundle.welfare_bundle_ref.model_dump(mode="json") == welfare_ref.model_dump(mode="json")
    assert bundle.ambiguity_certificate_ref is not None
    assert bundle.ambiguity_certificate_ref.model_dump(mode="json") == ambiguity_ref.model_dump(
        mode="json"
    )
    frontier_report = load_policy_frontier_report(cas_store, bundle.policy_frontier_report_ref)
    assert frontier_report.schema_version == "3.1"
    assert frontier_report.source_feasible_candidate_hashes == ()
    assert frontier_report.view_membership == {
        view_key: list(view_projection.ranked_frontier_hashes)
        for view_key, view_projection in frontier_report.view_projections.items()
    }
    assert frontier_report.global_frontier == []
    assert frontier_report.candidate_frontier == []
    limited_projection = frontier_report.view_projections["global_feasible"]
    assert limited_projection.ranked_frontier_hashes == ()
    assert limited_projection.assessment.status == "basis_limited"
    assert limited_projection.assessment.basis_scope.scope == "not_established"
    assert (
        outcome.state.policy_output_bundle_ref
        == outcome.state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF]
    )


def test_build_policy_output_bundle_preserves_run_local_candidate_frontier(
    execution_context,
    minimal_state,
    cas_store,
):
    known = _candidate()
    unknown = known.model_copy(update={"candidate_id": "candidate_without_evaluation"})
    source_state = minimal_state.model_copy(deep=True)
    source_ref = _persist_frontier_report(
        execution_context,
        state=source_state,
        loop_id=f"{source_state.run_id}:policy_search",
        search_result=_hierarchical_search_result_with_unknown(known, unknown),
    )
    source_report = load_policy_frontier_report(cas_store, source_ref)
    known_hash = known.candidate_hash()
    unknown_hash = unknown.candidate_hash()
    # A scored candidate still lacks a runtime-selected execution witness.
    # Neither its scalar nor the absence of a score establishes eligibility.
    assert source_report.source_feasible_candidate_hashes == ()
    assert set(source_report.eligibility_unknown_candidate_hashes) == {known_hash, unknown_hash}
    assert all(not row.primary_objectives for row in source_report.candidate_frontier)
    assert source_report.global_frontier == []

    welfare_ref, ambiguity_ref = _phase3_ready_refs(cas_store)
    state = minimal_state.model_copy(deep=True)
    state.params.update(
        {
            "workflow_id": "scientist_policy_design",
            "policy_mode": True,
            "policy_candidate_schema": known.model_dump(mode="json"),
            "policy_evaluation": _evaluation_vector(known).model_dump(mode="json"),
            "decision_readiness_contract": _readiness_contract().model_dump(mode="json"),
            "policy_brief": _policy_brief().model_dump(mode="json"),
            "translator_compliance": _translator_compliance().model_dump(mode="json"),
            "judge_verdict": _passing_judge_verdict(),
        }
    )
    state.artifacts_index[ARTIFACT_POLICY_FRONTIER_REPORT_REF] = source_ref
    state.artifacts_index[ARTIFACT_WELFARE_BUNDLE_REF] = welfare_ref
    state.artifacts_index[ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF] = ambiguity_ref

    outcome = BuildPolicyOutputBundleNode().execute(
        _claim_capable_context(execution_context), state
    )

    assert outcome.status == "ok"
    bundle = load_policy_artifact_bundle(
        cas_store,
        outcome.state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF],
    )
    assert bundle.policy_frontier_report_ref == source_ref
    assert outcome.state.artifacts_index[ARTIFACT_POLICY_FRONTIER_REPORT_REF] == source_ref
    report = load_policy_frontier_report(cas_store, bundle.policy_frontier_report_ref)
    assert report == source_report
    assert report.source_feasible_candidate_hashes == ()
    assert set(report.eligibility_unknown_candidate_hashes) == {known_hash, unknown_hash}
    assert {entry.candidate_hash for entry in report.candidate_frontier} == {
        known_hash,
        unknown_hash,
    }
    projection = report.view_projections["global_feasible"]
    assert report.global_frontier == []
    assert projection.ranked_frontier_hashes == ()
    assert projection.assessment.status == "denominator_limited"
    assert projection.assessment.basis_scope.scope == "not_established"


def test_build_policy_output_bundle_removal_probe_keeps_report_but_loses_candidate_rows(
    tmp_path,
    cas_store,
):
    import logging

    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.scientist.orchestration.engine.context import ExecutionContext
    from polisyos.scientist.orchestration.engine.executor import WorkflowExecutor
    from polisyos.scientist.orchestration.engine.registry import NodeRegistry
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.orchestration.engine.workflow_spec import (
        NodeInvocation,
        WorkflowSpec,
    )

    registry_bundle_ref = build_default_registry_bundle(
        cas_store, return_selected_profile=True
    ).bundle_ref
    run_id = "R_policy_output_frontier_removal"
    run = RunContext.start(
        store=cas_store,
        registry_bundle=registry_bundle_ref,
        run_id=run_id,
        run_dir=tmp_path / "run",
    )
    ctx = ExecutionContext(
        store=cas_store,
        run=run,
        logger=logging.getLogger("test.policy_output_frontier_removal"),
    )
    known = _candidate()
    unknown = known.model_copy(update={"candidate_id": "candidate_without_evaluation"})
    source_state = ExperimentState(
        run_id=run_id,
        inputs={INPUT_REGISTRY_BUNDLE_REF: registry_bundle_ref},
    )
    source_ref = _persist_frontier_report(
        ctx,
        state=source_state,
        loop_id=f"{source_state.run_id}:policy_search",
        search_result=_hierarchical_search_result_with_unknown(known, unknown),
    )
    source_report = load_policy_frontier_report(cas_store, source_ref)
    assert source_report.candidate_frontier

    welfare_ref, ambiguity_ref = _phase3_ready_refs(cas_store)
    state = source_state.model_copy(deep=True)
    state.params.update(
        {
            "workflow_id": "scientist_policy_design",
            "policy_mode": True,
            "policy_candidate_schema": known.model_dump(mode="json"),
            "policy_evaluation": _evaluation_vector(known).model_dump(mode="json"),
            "decision_readiness_contract": _readiness_contract().model_dump(mode="json"),
            "policy_brief": _policy_brief().model_dump(mode="json"),
            "translator_compliance": _translator_compliance().model_dump(mode="json"),
            "judge_verdict": _passing_judge_verdict(),
        }
    )
    state.artifacts_index[ARTIFACT_POLICY_FRONTIER_REPORT_REF] = source_ref
    state.artifacts_index[ARTIFACT_WELFARE_BUNDLE_REF] = welfare_ref
    state.artifacts_index[ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF] = ambiguity_ref

    original_build = PolicyArtifactBuilder.build
    captured_build_input: PolicyArtifactBuildInput | None = None
    captured_bundle_ref: ArtifactRef | None = None

    def _build_without_run_local_frontier_handoff(
        builder: PolicyArtifactBuilder,
        store: FileSystemCAS,
        build_input: PolicyArtifactBuildInput,
        *,
        claim_owner: ClaimLedgerOwnerPort,
    ) -> ArtifactRef:
        nonlocal captured_build_input, captured_bundle_ref
        captured_build_input = build_input
        captured_bundle_ref = original_build(
            builder,
            store,
            build_input.model_copy(
                update={
                    "run_local_frontier_report_ref": None,
                    "run_local_frontier_report_loop_id": None,
                }
            ),
            claim_owner=claim_owner,
        )
        return captured_bundle_ref

    node = BuildPolicyOutputBundleNode()
    registry = NodeRegistry()
    registry.register(node)
    workflow = WorkflowSpec(
        workflow_id="scientist_policy_design",
        nodes=[NodeInvocation(alias="build_bundle", node_id=node.spec.metadata.component_id)],
    )
    with patch.object(
        PolicyArtifactBuilder,
        "build",
        _build_without_run_local_frontier_handoff,
    ):
        result = WorkflowExecutor(_claim_capable_context(ctx), registry).execute(workflow, state)

    record = result.report.nodes[0]
    assert record.status == "fail"
    assert record.error is not None
    assert record.error.code == "phase5_validation_failed"
    assert record.error.details["phase5_currentness"] == "recomputed"
    assert any("six-judge" in item.lower() for item in record.error.details["gate_failures"])
    assert captured_build_input is not None
    assert captured_build_input.run_local_frontier_report_ref == source_ref
    assert captured_bundle_ref is not None
    assert ARTIFACT_POLICY_OUTPUT_BUNDLE_REF not in result.state.artifacts_index
    assert state.artifacts_index[ARTIFACT_POLICY_FRONTIER_REPORT_REF] == source_ref
    assert load_policy_frontier_report(cas_store, source_ref).candidate_frontier
    bundle = load_policy_artifact_bundle(cas_store, captured_bundle_ref)
    assert bundle.policy_frontier_report_ref != source_ref
    limited_report = load_policy_frontier_report(cas_store, bundle.policy_frontier_report_ref)
    assert limited_report.candidate_frontier == []
    assert limited_report.global_frontier == []
    assert limited_report.view_projections["global_feasible"].assessment.status == "basis_limited"


def test_build_policy_output_bundle_mismatched_frontier_run_does_not_block_candidate_output(
    execution_context,
    minimal_state,
    cas_store,
):
    known = _candidate()
    unknown = known.model_copy(update={"candidate_id": "candidate_without_evaluation"})
    prior_run_state = minimal_state.model_copy(update={"run_id": "R_prior"}, deep=True)
    prior_ref = _persist_frontier_report(
        execution_context,
        state=prior_run_state,
        loop_id=f"{prior_run_state.run_id}:policy_search",
        search_result=_hierarchical_search_result_with_unknown(known, unknown),
    )
    prior_report = load_policy_frontier_report(cas_store, prior_ref)
    assert prior_report.metadata["source_run_id"] == "R_prior"
    assert prior_report.candidate_frontier

    welfare_ref, ambiguity_ref = _phase3_ready_refs(cas_store)
    state = minimal_state.model_copy(deep=True)
    state.params.update(
        {
            "workflow_id": "scientist_policy_design",
            "policy_mode": True,
            "policy_candidate_schema": known.model_dump(mode="json"),
            "policy_evaluation": _evaluation_vector(known).model_dump(mode="json"),
            "decision_readiness_contract": _readiness_contract().model_dump(mode="json"),
            "policy_brief": _policy_brief().model_dump(mode="json"),
            "translator_compliance": _translator_compliance().model_dump(mode="json"),
            "judge_verdict": _passing_judge_verdict(),
        }
    )
    state.artifacts_index[ARTIFACT_POLICY_FRONTIER_REPORT_REF] = prior_ref
    state.artifacts_index[ARTIFACT_WELFARE_BUNDLE_REF] = welfare_ref
    state.artifacts_index[ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF] = ambiguity_ref

    outcome = BuildPolicyOutputBundleNode().execute(
        _claim_capable_context(execution_context), state
    )

    assert outcome.status == "ok"
    assert any(
        event.code == "policy_output_bundle.frontier_source_not_preserved"
        and event.attrs.get("reason") == "frontier_source_report_run_mismatch"
        for event in outcome.events
    )
    bundle = load_policy_artifact_bundle(
        cas_store,
        outcome.state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF],
    )
    limited_report = load_policy_frontier_report(cas_store, bundle.policy_frontier_report_ref)
    assert limited_report.schema_version == "3.1"
    assert limited_report.source_feasible_candidate_hashes == ()
    assert limited_report.view_membership == {
        view_key: list(view_projection.ranked_frontier_hashes)
        for view_key, view_projection in limited_report.view_projections.items()
    }
    assert limited_report.global_frontier == []
    assert limited_report.candidate_frontier == []
    limited_projection = limited_report.view_projections["global_feasible"]
    assert limited_projection.ranked_frontier_hashes == ()
    assert limited_projection.assessment.status == "basis_limited"
    assert limited_projection.assessment.basis_scope.scope == "not_established"


@pytest.mark.parametrize("projection_profile", ["live_split", "retained_reuse", "legacy"])
def test_policy_output_audit_retains_funnel_continuation_after_state_roundtrip(
    tmp_path: Path,
    execution_context: ExecutionContext,
    minimal_state: ExperimentState,
    cas_store: FileSystemCAS,
    projection_profile: str,
) -> None:
    from dataclasses import replace

    from polisyos.scientist.methods.search.funnel.level2_causal import Level2CausalPlausibility
    from polisyos.scientist.methods.search.funnel.orchestrator import FunnelOrchestrator
    from polisyos.scientist.nodes.builtins.decide.policy_blueprint_runtime_reporting import (
        _serialize_funnel_outcome,
    )

    candidate = _candidate()
    subject = {"candidate_id": candidate.candidate_id}
    funnel = FunnelOrchestrator([Level2CausalPlausibility()])
    first = funnel.submit(subject, {"dataset_version": "v1"})
    historical = funnel.advance(first)
    next_context = {"dataset_version": "v2"}
    linked = funnel.submit(subject, next_context, _prior_attempt_id=first.ticket_id)
    funnel.advance(linked, policy="stage_a")
    assert linked is funnel.submit(subject, next_context, _prior_attempt_id=linked.ticket_id)
    live = funnel.advance(linked)

    assert live.parent_ticket_id == first.ticket_id
    assert live.lineage == (first.ticket_id, linked.ticket_id)
    assert live.continuation_reason == "live_split_gates_rechecked"
    assert live.result_reuse_source_ticket_id is None
    assert len(historical.trace) == len(live.prior_attempt_trace) == 1
    assert len(live.trace) == 2
    assert live.compute_cost_usd == sum(step.compute_cost_usd or 0.0 for step in live.trace)
    assert historical.compute_cost_usd is not None and historical.compute_cost_usd > 0.0
    assert [attempt.ticket_id for attempt in live.prior_attempt_history] == [first.ticket_id]

    if projection_profile == "retained_reuse":
        # Read a historical reuse record through the current projection contract.
        live = replace(
            live,
            trace=historical.trace,
            stage_results=historical.stage_results,
            final_result=historical.final_result,
            compute_cost_usd=None,
            compute_cost_origin="unknown",
            continuation_reason="compatible_result_reused",
            result_reuse_source_ticket_id=first.ticket_id,
        )
    projection = _serialize_funnel_outcome(live)
    if projection_profile == "legacy":
        for key in ("parent_ticket_id", "lineage", "continuation_reason"):
            projection.pop(key, None)

    state = minimal_state.model_copy(deep=True)
    state.params.update(
        {
            "workflow_id": "scientist_policy_design",
            "policy_mode": True,
            "policy_candidate_schema": candidate.model_dump(mode="json"),
            "policy_evaluation": _evaluation_vector(candidate).model_dump(mode="json"),
            "decision_readiness_contract": _readiness_contract().model_dump(mode="json"),
            "policy_brief": _policy_brief().model_dump(mode="json"),
            "translator_compliance": _translator_compliance().model_dump(mode="json"),
            "judge_verdict": _passing_judge_verdict(),
            "funnel_outcome": projection,
        }
    )
    welfare_ref, ambiguity_ref = _phase3_ready_refs(cas_store)
    state.artifacts_index[ARTIFACT_WELFARE_BUNDLE_REF] = welfare_ref
    state.artifacts_index[ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF] = ambiguity_ref
    restored_state = ExperimentState.model_validate_json(state.model_dump_json())
    output = BuildPolicyOutputBundleNode().execute(
        _claim_capable_context(execution_context), restored_state
    )
    assert output.status == "ok", output.error

    fresh_reader = FileSystemCAS.open_existing_read_only(tmp_path)
    bundle = load_policy_artifact_bundle(
        fresh_reader, output.state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF]
    )
    audit = load_replayable_audit_bundle(fresh_reader, bundle.replayable_audit_bundle_ref)
    retained = audit.runtime_params_snapshot["funnel_outcome"]
    assert retained == projection
    assert retained["prior_attempt_ticket_id"] == first.ticket_id
    assert retained["prior_attempt_history_status"] == "complete"
    assert retained["prior_attempt_history"] == [
        {"ticket_id": first.ticket_id, "trace": retained["prior_attempt_trace"]}
    ]
    assert retained["prior_attempt_trace"][0]["compute_cost_usd"] == historical.compute_cost_usd
    assert retained["compute_cost_usd"] == live.compute_cost_usd
    assert len(retained["trace"]) == len(live.trace)

    if projection_profile == "legacy":
        assert all(
            key not in retained for key in ("parent_ticket_id", "lineage", "continuation_reason")
        )
    else:
        assert retained["parent_ticket_id"] == first.ticket_id
        assert retained["lineage"] == [first.ticket_id, linked.ticket_id]
        assert retained["continuation_reason"] == live.continuation_reason
    if projection_profile == "retained_reuse":
        assert retained["result_reuse_source_ticket_id"] == first.ticket_id
    else:
        assert "result_reuse_source_ticket_id" not in retained


def test_build_policy_output_bundle_propagates_actionable_side_information(
    execution_context,
    minimal_state,
    cas_store,
):
    candidate = _candidate()
    welfare_ref, ambiguity_ref = _phase3_ready_refs(cas_store)
    side_info_ref = persist_actionable_side_information(
        cas_store,
        ActionableSideInformation(candidate_id=candidate.candidate_id),
    )
    funnel_outcome = FunnelOutcome(
        ticket_id="ticket_policy",
        candidate_hash=candidate.candidate_hash(),
        trace=[],
        stage_results={},
        final_result=FunnelStageResult(
            policy_candidate={},
            objective_value=1.0,
            is_promising=True,
            stage_name="funnel_L6_promotion",
            uncertainty_envelope=UncertaintyEnvelope.deterministic(),
        ),
        failure_cards=[],
        uncertainty_envelope=UncertaintyEnvelope.deterministic(),
        compute_cost_usd=0.5,
        compute_cost_origin="estimated",
        degradation_mode="normal",
        final_action="complete",
        completed=True,
        audit_refs=[side_info_ref],
        actionable_side_information_refs=[side_info_ref],
    )

    state = minimal_state.model_copy(deep=True)
    state.params.update(
        {
            "workflow_id": "scientist_policy_design",
            "policy_mode": True,
            "policy_candidate_schema": candidate.model_dump(mode="json"),
            "policy_evaluation": _evaluation_vector(candidate).model_dump(mode="json"),
            "decision_readiness_contract": _readiness_contract().model_dump(mode="json"),
            "policy_brief": _policy_brief().model_dump(mode="json"),
            "translator_compliance": _translator_compliance().model_dump(mode="json"),
            "judge_verdict": _passing_judge_verdict(),
            "funnel_outcome": funnel_outcome,
        }
    )
    state.artifacts_index[ARTIFACT_WELFARE_BUNDLE_REF] = welfare_ref
    state.artifacts_index[ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF] = ambiguity_ref

    outcome = BuildPolicyOutputBundleNode().execute(
        _claim_capable_context(execution_context), state
    )

    assert outcome.status == "ok"
    bundle = load_policy_artifact_bundle(
        cas_store,
        outcome.state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF],
    )
    audit_bundle = load_replayable_audit_bundle(cas_store, bundle.replayable_audit_bundle_ref)

    assert [ref.artifact_id for ref in bundle.actionable_side_information_refs] == [
        side_info_ref.artifact_id
    ]
    assert [ref.artifact_id for ref in bundle.audit_refs] == [side_info_ref.artifact_id]
    assert [ref.artifact_id for ref in audit_bundle.actionable_side_information_refs] == [
        side_info_ref.artifact_id
    ]


def test_build_policy_output_bundle_fails_when_required_inputs_missing(
    execution_context, minimal_state
):
    state = minimal_state.model_copy(deep=True)
    state.params.update({"workflow_id": "scientist_policy_design", "policy_mode": True})

    outcome = BuildPolicyOutputBundleNode().execute(
        _claim_capable_context(execution_context), state
    )

    assert outcome.status == "fail"
    assert outcome.error is not None


def test_build_policy_output_bundle_refuses_when_phase3_gate_missing(
    execution_context,
    minimal_state,
):
    candidate = _candidate()
    state = minimal_state.model_copy(deep=True)
    state.params.update(
        {
            "workflow_id": "scientist_policy_design",
            "policy_mode": True,
            "policy_candidate_schema": candidate.model_dump(mode="json"),
            "policy_evaluation": _evaluation_vector(candidate).model_dump(mode="json"),
            "decision_readiness_contract": _readiness_contract().model_dump(mode="json"),
            "policy_brief": _policy_brief().model_dump(mode="json"),
            "translator_compliance": _translator_compliance().model_dump(mode="json"),
            "judge_verdict": _passing_judge_verdict(),
        }
    )

    outcome = BuildPolicyOutputBundleNode().execute(
        _claim_capable_context(execution_context), state
    )

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert "phase3.welfare_missing" in outcome.error.message
    assert ARTIFACT_POLICY_OUTPUT_BUNDLE_REF not in outcome.state.artifacts_index


def test_build_policy_output_bundle_embeds_calibration_validation_summary(
    tmp_path: Path,
    execution_context,
    minimal_state,
    cas_store,
) -> None:
    from polisyos.scientist.governance.accountability import (
        build_governance_accountability_artifact,
        persist_governance_accountability_artifact,
    )
    from polisyos.scientist.governance.calibration_validation import (
        load_calibration_validation_bundle,
    )
    from polisyos.scientist.policy_design.schema import persist_policy_candidate_schema

    candidate = _candidate()
    welfare_ref, ambiguity_ref = _phase3_ready_refs(cas_store)
    state = minimal_state.model_copy(deep=True)
    candidate_ref = persist_policy_candidate_schema(
        cas_store,
        candidate,
        return_selected_profile=True,
    )
    backtest_matrix, candidate_input = _persist_bound_policy_backtest_matrix(
        cas_store, tmp_path, candidate_ref
    )
    assert backtest_matrix.backtest_report_ref is not None
    report_manifest = cas_store.get_manifest(
        ArtifactRef.model_validate(backtest_matrix.backtest_report_ref.model_dump(mode="json"))
    )
    assert [edge for edge in report_manifest.inputs if edge.role == "candidate"] == [
        candidate_input
    ]
    accountability_artifact = build_governance_accountability_artifact(
        run_id="R_policy_c5b",
        candidate_ref=candidate_ref,
        governance_verdict="approve",
        eligible_for_promotion=False,
        stress_summary={"worst_scenario": StressScenarioKind.TRADE_DISRUPTION.value},
    )
    accountability_ref = persist_governance_accountability_artifact(
        cas_store, accountability_artifact, inputs=[candidate_input]
    )
    calibration_bundle = CalibrationValidationBundle(
        run_id="R_policy_c5b",
        candidate_ref=candidate_ref,
        governance_verdict="approve",
        status="completed",
        backtest_matrix=backtest_matrix,
        stress_scenarios=StressScenarioResult(
            report_id="stress_policy",
            robustness_score=0.73,
            worst_scenario=StressScenarioKind.TRADE_DISRUPTION,
        ),
        leaderboard_entry=CalibrationLeaderboardEntry(
            entry_id="leaderboard_policy",
            run_id="R_policy_c5b",
            candidate_ref=candidate_ref,
            metrics=CalibrationLeaderboardMetrics(
                calibration_fit_score=0.88,
                backtest_matrix_score=backtest_matrix.composite_score,
                stress_robustness_score=0.73,
                specification_curve_robustness=0.7,
                transportability_score=0.81,
                interference_fit=0.76,
                strategic_response_plausibility=0.82,
                governance_verdict="approve",
                adversarial_passed=True,
                eligible_for_promotion=True,
                composite_score=0.8,
            ),
            worst_backtest_kind=backtest_matrix.worst_kind,
            worst_stress_scenario=StressScenarioKind.TRADE_DISRUPTION,
        ),
        governance_accountability_ref=accountability_ref,
        governance_accountability_summary=accountability_artifact.compact_summary(),
    )
    calibration_validation_ref = persist_calibration_validation_bundle(
        cas_store,
        calibration_bundle,
        inputs=[candidate_input],
        return_selected_profile=True,
    )
    assert calibration_validation_ref.manifest_profile_sha256 is not None
    state.params.update(
        {
            "workflow_id": "scientist_policy_design",
            "policy_mode": True,
            "policy_candidate_schema": candidate.model_dump(mode="json"),
            "policy_evaluation": _evaluation_vector(candidate).model_dump(mode="json"),
            "decision_readiness_contract": _readiness_contract().model_dump(mode="json"),
            "policy_brief": _policy_brief().model_dump(mode="json"),
            "translator_compliance": _translator_compliance().model_dump(mode="json"),
            "judge_verdict": _passing_judge_verdict(),
        }
    )
    state.artifacts_index[ARTIFACT_CALIBRATION_VALIDATION_BUNDLE_REF] = calibration_validation_ref
    state.artifacts_index[ARTIFACT_WELFARE_BUNDLE_REF] = welfare_ref
    state.artifacts_index[ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF] = ambiguity_ref

    outcome = BuildPolicyOutputBundleNode().execute(
        _claim_capable_context(execution_context), state
    )

    assert outcome.status == "ok"
    bundle = load_policy_artifact_bundle(
        cas_store,
        outcome.state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF],
    )
    dossier = load_champion_policy_dossier(cas_store, bundle.champion_policy_dossier_ref)
    fresh_calibration = load_calibration_validation_bundle(cas_store, calibration_validation_ref)
    assert fresh_calibration.leaderboard_entry is not None
    assert fresh_calibration.backtest_matrix is not None
    assert dossier.calibration_validation_summary == fresh_calibration.readout_summary()
    assert dossier.calibration_validation_summary["backtest_report_status"] == "available"
    assert dossier.calibration_validation_summary["composite_score_purpose"] == (
        "candidate_diagnostic"
    )
    assert fresh_calibration.backtest_matrix.worst_kind is not None
    assert dossier.calibration_validation_summary["composite_score"] == (
        fresh_calibration.leaderboard_entry.metrics.composite_score
    )
    assert dossier.calibration_validation_summary["composite_score"] is not None
    assert dossier.calibration_validation_summary["worst_backtest_kind"] == (
        fresh_calibration.leaderboard_entry.worst_backtest_kind.value
    )
    assert dossier.calibration_validation_summary["eligible_for_promotion"] is False
    assert dossier.accountability_summary["risk_weighted_verdict"] == "needs_revision"
    assert bundle.governance_accountability_artifact_ref is not None

    # A self-reported Matrix score without its report edge is withheld by the same consumer.
    unlinked_bundle = calibration_bundle.model_copy(
        update={
            "backtest_matrix": backtest_matrix.model_copy(update={"backtest_report_ref": None})
        },
        deep=True,
    )
    unlinked_ref = persist_calibration_validation_bundle(
        cas_store,
        unlinked_bundle,
        inputs=[candidate_input],
        return_selected_profile=True,
    )
    assert unlinked_ref != calibration_validation_ref
    unlinked_calibration = load_calibration_validation_bundle(cas_store, unlinked_ref)
    unlinked_summary = unlinked_calibration.readout_summary()
    assert unlinked_summary["backtest_report_status"] == "not_linked"
    assert unlinked_summary["composite_score"] is None
    assert unlinked_summary["worst_backtest_kind"] is None
    assert unlinked_summary["eligible_for_promotion"] is False
    assert "backtest_matrix_report_not_established" in unlinked_summary["gap_flags"]


def test_build_policy_output_bundle_degrades_invalid_distributional_report(
    execution_context,
    minimal_state,
    cas_store,
) -> None:
    candidate = _candidate()
    welfare_ref, ambiguity_ref = _phase3_ready_refs(cas_store)
    invalid_ref = cas_store.put_json(
        ["invalid"],
        PutOptions(kind="ir.distributional_report", media_type="application/json"),
    )
    state = minimal_state.model_copy(deep=True)
    state.params.update(
        {
            "workflow_id": "scientist_policy_design",
            "policy_mode": True,
            "policy_candidate_schema": candidate.model_dump(mode="json"),
            "policy_evaluation": _evaluation_vector(candidate).model_dump(mode="json"),
            "decision_readiness_contract": _readiness_contract().model_dump(mode="json"),
            "policy_brief": _policy_brief().model_dump(mode="json"),
            "translator_compliance": _translator_compliance().model_dump(mode="json"),
            "judge_verdict": _passing_judge_verdict(),
        }
    )
    state.artifacts_index[ARTIFACT_DISTRIBUTIONAL_REPORT_REF] = invalid_ref
    state.artifacts_index[ARTIFACT_WELFARE_BUNDLE_REF] = welfare_ref
    state.artifacts_index[ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF] = ambiguity_ref

    outcome = BuildPolicyOutputBundleNode().execute(
        _claim_capable_context(execution_context), state
    )

    assert outcome.status == "ok"
    assert ARTIFACT_POLICY_OUTPUT_BUNDLE_REF in outcome.state.artifacts_index
    assert any(
        event.code == "policy_output_bundle.optional_artifact_degraded"
        and event.attrs.get("reason") == "distributional_report_load_failed"
        for event in outcome.events
    )


def test_build_policy_output_bundle_degrades_invalid_uncertainty_envelope(
    execution_context,
    minimal_state,
    cas_store,
) -> None:
    candidate = _candidate()
    welfare_ref, ambiguity_ref = _phase3_ready_refs(cas_store)
    invalid_ref = cas_store.put_json(
        ["invalid"],
        PutOptions(kind="ir.uncertainty_envelope", media_type="application/json"),
    )
    state = minimal_state.model_copy(deep=True)
    state.params.update(
        {
            "workflow_id": "scientist_policy_design",
            "policy_mode": True,
            "policy_candidate_schema": candidate.model_dump(mode="json"),
            "policy_evaluation": _evaluation_vector(candidate).model_dump(mode="json"),
            "decision_readiness_contract": _readiness_contract().model_dump(mode="json"),
            "policy_brief": _policy_brief().model_dump(mode="json"),
            "translator_compliance": _translator_compliance().model_dump(mode="json"),
            "judge_verdict": _passing_judge_verdict(),
        }
    )
    state.artifacts_index[ARTIFACT_CAUSAL_ENVELOPE_REF] = invalid_ref
    state.artifacts_index[ARTIFACT_WELFARE_BUNDLE_REF] = welfare_ref
    state.artifacts_index[ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF] = ambiguity_ref

    outcome = BuildPolicyOutputBundleNode().execute(
        _claim_capable_context(execution_context), state
    )

    assert outcome.status == "ok"
    assert ARTIFACT_POLICY_OUTPUT_BUNDLE_REF in outcome.state.artifacts_index
    assert any(
        event.code == "policy_output_bundle.optional_artifact_degraded"
        and event.attrs.get("reason") == "uncertainty_envelope_load_failed"
        for event in outcome.events
    )


def test_build_policy_output_bundle_uses_branch_state_for_declared_outputs(
    execution_context,
    minimal_state,
):
    candidate = _candidate()
    welfare_ref, ambiguity_ref = _phase3_ready_refs(execution_context.store)
    state = minimal_state.model_copy(deep=True)
    state.params.update(
        {
            "workflow_id": "scientist_policy_design",
            "policy_mode": True,
            "policy_candidate_schema": candidate.model_dump(mode="json"),
            "policy_evaluation": _evaluation_vector(candidate).model_dump(mode="json"),
            "decision_readiness_contract": _readiness_contract().model_dump(mode="json"),
            "policy_brief": _policy_brief().model_dump(mode="json"),
            "translator_compliance": _translator_compliance().model_dump(mode="json"),
            "judge_verdict": _passing_judge_verdict(),
            "nested": {"baseline": True},
        }
    )
    state.artifacts_index[ARTIFACT_WELFARE_BUNDLE_REF] = welfare_ref
    state.artifacts_index[ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF] = ambiguity_ref
    observed: dict[str, tuple[str, ...]] = {}

    def _spy_branch(base_state, *, write_paths=()):
        observed["write_paths"] = tuple(write_paths)
        return real_branch_state(base_state, write_paths=write_paths)

    with patch(
        "polisyos.scientist.nodes.builtins.decide.build_policy_output_bundle.branch_state",
        _spy_branch,
    ):
        outcome = BuildPolicyOutputBundleNode().execute(
            _claim_capable_context(execution_context), state
        )

    assert outcome.status == "ok"
    assert observed["write_paths"] == tuple(BuildPolicyOutputBundleNode().spec.state_writes)
    assert state.params["nested"] == {"baseline": True}
    assert state.policy_output_bundle_ref is None
    assert ARTIFACT_POLICY_OUTPUT_BUNDLE_REF not in state.artifacts_index
    assert outcome.state.policy_output_bundle_ref is not None
    assert ARTIFACT_POLICY_OUTPUT_BUNDLE_REF in outcome.state.artifacts_index


def test_decision_packet_not_mutated_when_policy_bundle_absent(tmp_path) -> None:
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.scientist.orchestration.engine.context import ExecutionContext
    from polisyos.scientist.orchestration.engine.state import ExperimentState

    store = FileSystemCAS(tmp_path)
    registry_bundle = build_default_registry_bundle(store).bundle_ref
    run = RunContext.start(
        store=store, registry_bundle=registry_bundle, run_id="R_packet_no_policy"
    )
    import logging

    ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger("test.packet"))

    trinity_ref = store.put_json(
        {"trinity": {}},
        PutOptions(
            kind="ir.trinity_bundle",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.TrinityBundle", version="1.0"),
        ),
    )
    data_snapshot_ref = store.put_json(
        {"data_ref": None},
        PutOptions(kind="fabric.data_snapshot", media_type="application/json"),
    )
    state = ExperimentState(
        run_id="R_packet_no_policy",
        inputs={
            INPUT_TRINITY_BUNDLE_REF: trinity_ref,
            INPUT_REGISTRY_BUNDLE_REF: registry_bundle,
            INPUT_DATA_SNAPSHOT_REF: data_snapshot_ref,
        },
        params={"random_seed": 1},
    )

    outcome = BuildDecisionPacketNode().execute(ctx, state)
    payload = from_canonical_bytes(store.get_bytes(outcome.artifacts[0].artifact_id))

    assert "policy_output_bundle" not in payload


def test_decision_packet_records_degraded_path_for_invalid_policy_bundle(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import logging

    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.scientist.nodes.builtins.state_keys import ARTIFACT_DECISION_PACKET_REF
    from polisyos.scientist.orchestration.engine.context import ExecutionContext
    from polisyos.scientist.orchestration.engine.executor import WorkflowExecutor
    from polisyos.scientist.orchestration.engine.registry import NodeRegistry
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.orchestration.engine.workflow_spec import (
        NodeInvocation,
        WorkflowSpec,
    )
    from tests.unit.foundry.validation.test_phase2_judge_stack import _phase5_judge_inputs

    store = FileSystemCAS(tmp_path)
    registry_bundle = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
    run = RunContext.start(
        store=store,
        registry_bundle=registry_bundle,
        run_id="R_packet_invalid_policy_bundle",
        run_dir=tmp_path / "run",
    )
    ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger("test.packet.policy"))

    trinity_ref = store.put_json(
        {"trinity": {}},
        PutOptions(
            kind="ir.trinity_bundle",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.TrinityBundle", version="1.0"),
        ),
        return_selected_profile=True,
    )
    data_snapshot_ref = store.put_json(
        {"data_ref": None},
        PutOptions(kind="fabric.data_snapshot", media_type="application/json"),
        return_selected_profile=True,
    )
    invalid_policy_bundle_ref = store.put_json(
        ["invalid"],
        PutOptions(kind="scientist.policy_output_bundle", media_type="application/json"),
        return_selected_profile=True,
    )
    judge_inputs = _phase5_judge_inputs(
        store, "R_packet_invalid_policy_bundle", tmp_path, monkeypatch
    )
    state = ExperimentState(
        run_id="R_packet_invalid_policy_bundle",
        inputs={
            "policy_candidate_ref": ArtifactRef.model_validate(judge_inputs["candidate_ref"]),
            "policy_evaluation_ref": ArtifactRef.model_validate(judge_inputs["evaluation_ref"]),
            INPUT_TRINITY_BUNDLE_REF: trinity_ref,
            INPUT_REGISTRY_BUNDLE_REF: registry_bundle,
            INPUT_DATA_SNAPSHOT_REF: data_snapshot_ref,
        },
        artifacts_index={ARTIFACT_POLICY_OUTPUT_BUNDLE_REF: invalid_policy_bundle_ref},
        params={
            "random_seed": 1,
            "phase5_judge_input_bundle": judge_inputs,
        },
    )
    node = BuildDecisionPacketNode()
    registry = NodeRegistry()
    registry.register(node)
    workflow = WorkflowSpec(
        workflow_id="decision_packet_invalid_policy_bundle_probe",
        nodes=[NodeInvocation(alias="build_packet", node_id=node.spec.metadata.component_id)],
    )

    result = WorkflowExecutor(ctx, registry).execute(workflow, state)
    packet_record = result.report.nodes[0]
    assert packet_record.status == "ok", packet_record.error
    packet_ref = result.state.artifacts_index[ARTIFACT_DECISION_PACKET_REF]
    payload = from_canonical_bytes(store.get_bytes(packet_ref))
    degraded_reasons = [item["reason"] for item in payload["degraded_paths"]]

    assert "policy_output_bundle" not in payload
    assert "policy_output_bundle_load_failed" in degraded_reasons
    assert payload["analysis_limits"]["decision_packet_degraded"] is True


def test_owner_basis_covers_inline_and_trinity_sources_across_resolver_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fresh consumers recompute inline and Trinity source branches from attempt inputs."""
    import asyncio
    import logging

    from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.core.trace.record import TraceRecord
    from polisyos.scientist.nodes.builtins.decide import (
        policy_runtime_request as runtime_request_module,
    )
    from polisyos.scientist.nodes.builtins.decide import (
        run_policy_translation as translation_module,
    )
    from polisyos.scientist.nodes.builtins.decide import (
        run_translator_compliance as compliance_module,
    )
    from polisyos.scientist.nodes.builtins.decide.build_policy_output_bundle import (
        _candidate_source_pointer,
    )
    from polisyos.scientist.nodes.builtins.decide.build_policy_output_bundle import (
        _resolve_candidate as build_resolve_candidate,
    )
    from polisyos.scientist.nodes.builtins.decide.policy_runtime_request import (
        resolve_policy_runtime_request,
    )
    from polisyos.scientist.nodes.builtins.decide.run_policy_translation import (
        RunPolicyTranslationNode,
    )
    from polisyos.scientist.nodes.builtins.decide.run_translator_compliance import (
        RunTranslatorComplianceNode,
    )
    from polisyos.scientist.orchestration.engine.async_executor import AsyncWorkflowExecutor
    from polisyos.scientist.orchestration.engine.context import (
        ExecutionContext,
        _EngineInvocationBinding,
    )
    from polisyos.scientist.orchestration.engine.executor import WorkflowExecutor
    from polisyos.scientist.orchestration.engine.protocol import NodeError, NodeOutcome, NodeSpec
    from polisyos.scientist.orchestration.engine.registry import NodeRegistry
    from polisyos.scientist.orchestration.engine.retry import RetryPolicy
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec
    from polisyos.scientist.policy_design.phase3 import (
        _resolve_candidate as phase3_resolve_candidate,
    )
    from polisyos.scientist.policy_design.schema import persist_policy_candidate_schema

    store = FileSystemCAS(tmp_path)
    registry_bundle_ref = build_default_registry_bundle(
        store, return_selected_profile=True
    ).bundle_ref
    candidate_a = _candidate().model_copy(update={"candidate_id": "inline_candidate_a"})
    candidate_b = _candidate().model_copy(update={"candidate_id": "inline_candidate_b"})
    ref_b = persist_policy_candidate_schema(store, candidate_b, return_selected_profile=True)
    from polisyos.ir.trinity.loaders import persist_trinity_bundle_artifact

    trinity_ref = persist_trinity_bundle_artifact(_ensure_ir_artifact_store(store), _bundle())
    component_id = ComponentId.parse("scientist.node_candidate_origin_branches@1.0.0")
    selected: list[tuple[str | None, ArtifactRef | None]] = []
    route_selections: list[tuple[str, ArtifactRef | None]] = []

    class _CandidateResolverReached(Exception):
        """Stop a public caller immediately after its shared candidate resolution."""

    def _capture_candidate(
        _ctx: ExecutionContext,
        _state: ExperimentState,
        candidate: PolicyCandidateSchema,
        candidate_ref: ArtifactRef | None,
        *_args: object,
    ) -> NoReturn:
        route_selections.append((candidate.candidate_id, candidate_ref))
        raise _CandidateResolverReached

    class CandidateOriginBranchNode:
        def __init__(self) -> None:
            self.calls = 0
            self._spec = NodeSpec(
                metadata=ComponentMetadata(
                    component_id=component_id,
                    kind=ComponentKind.SCIENTIST_NODE,
                    abi_targets={"world_abi": "1.x"},
                    display_name="Candidate Origin Branch Probe",
                    description="Exercises the real candidate source selection branches.",
                    capabilities=Capability.SCIENTIST_NODE,
                )
            )

        @property
        def spec(self) -> NodeSpec:
            return self._spec

        def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
            self.calls += 1
            candidate, candidate_ref = build_resolve_candidate(ctx, state)
            phase3_candidate = phase3_resolve_candidate(ctx, state)
            assert candidate is not None and phase3_candidate is not None
            assert phase3_candidate.candidate_id == candidate.candidate_id
            selected.append((candidate.candidate_id, candidate_ref))
            # This user-emitted event claims another branch after selection.
            ctx.run.emit("runtime.parameters", "RUNTIME_PARAMETER_SELECTED", outputs=[ref_b])
            if self.calls == 1:
                return NodeOutcome(
                    status="fail",
                    state=state,
                    error=NodeError(code="node.exception", message="retry origin probe"),
                )
            return NodeOutcome(status="ok", state=state)

    cases: tuple[
        tuple[str, dict[str, object], dict[str, object], tuple[str, ArtifactRef | None], str, bool],
        ...,
    ] = (
        (
            "inline",
            {
                "policy_candidate_schema": candidate_a.model_dump(mode="json"),
                "policy_candidate_ref": ref_b.model_dump(mode="json"),
            },
            {},
            ("inline_candidate_a", None),
            "/params/policy_candidate_schema",
            False,
        ),
        (
            "trinity",
            {"policy_candidate_id": "candidate_from_trinity"},
            {INPUT_TRINITY_BUNDLE_REF: trinity_ref},
            (
                "candidate_from_trinity",
                ArtifactRef.model_validate(trinity_ref.model_dump(mode="json")),
            ),
            f"/inputs/{INPUT_TRINITY_BUNDLE_REF}",
            True,
        ),
    )
    for run_name, params, inputs, expected, expected_pointer, use_async in cases:
        run_id = f"R_candidate_origin_{run_name}"
        run = RunContext.start(
            store=store,
            registry_bundle=registry_bundle_ref,
            run_id=run_id,
        )
        ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger(run_id))
        state = ExperimentState(run_id=run_id, params=params, inputs=inputs)
        registry = NodeRegistry()
        registry.register(CandidateOriginBranchNode())
        workflow = WorkflowSpec(
            workflow_id="candidate_origin_branches",
            nodes=[
                NodeInvocation(
                    alias="resolve",
                    node_id=component_id,
                    retry=RetryPolicy(max_retries=1, backoff_base_s=0.1, jitter="none"),
                )
            ],
        )
        if use_async:
            asyncio.run(AsyncWorkflowExecutor(ctx, registry).execute(workflow, state))
        else:
            WorkflowExecutor(ctx, registry).execute(workflow, state)

        attempts = run.read_runtime_invocation_attempts()
        matching = sorted(
            (attempt for attempt in attempts if attempt.basis.node_alias == "resolve"),
            key=lambda attempt: attempt.basis.attempt_number,
        )
        assert len(matching) == 2
        assert [attempt.outcome.status for attempt in matching if attempt.outcome is not None] == [
            "fail",
            "ok",
        ]
        failed_attempt, attempt = matching
        assert failed_attempt.outcome is not None
        for recorded_attempt in matching:
            source_state = ExperimentState.model_validate(
                from_canonical_bytes(store.get_bytes(recorded_attempt.basis.input_state_ref))
            )
            attempt_ctx = ExecutionContext(
                store=store,
                run=run,
                logger=logging.getLogger(f"{run_id}.attempt"),
                _engine_invocation=_EngineInvocationBinding(
                    run_id=run_id,
                    attempt_id=recorded_attempt.basis.attempt_id,
                    basis_ref=recorded_attempt.basis_ref,
                ),
            )
            source_candidate, source_ref = build_resolve_candidate(attempt_ctx, source_state)
            assert source_candidate is not None
            assert (source_candidate.candidate_id, source_ref) == expected
            if recorded_attempt.outcome is failed_attempt.outcome:
                success_required_ctx = ExecutionContext(
                    store=store,
                    run=run,
                    logger=logging.getLogger(f"{run_id}.failed"),
                    _engine_invocation=_EngineInvocationBinding(
                        run_id=run_id,
                        attempt_id=recorded_attempt.basis.attempt_id,
                        basis_ref=recorded_attempt.basis_ref,
                        require_successful_completion=True,
                    ),
                )
                with pytest.raises(
                    ValueError,
                    match="runtime_candidate_invocation_not_successful",
                ):
                    build_resolve_candidate(success_required_ctx, source_state)
        source_state = ExperimentState.model_validate(
            from_canonical_bytes(store.get_bytes(attempt.basis.input_state_ref))
        )
        fresh_ctx = ExecutionContext(
            store=store,
            run=run,
            logger=logging.getLogger(f"{run_id}.fresh"),
            _engine_invocation=_EngineInvocationBinding(
                run_id=run_id,
                attempt_id=attempt.basis.attempt_id,
                basis_ref=attempt.basis_ref,
                require_successful_completion=True,
            ),
        )
        assert _candidate_source_pointer(source_state) == expected_pointer
        candidate, candidate_ref = build_resolve_candidate(fresh_ctx, source_state)
        assert candidate is not None
        assert (candidate.candidate_id, candidate_ref) == expected

        route_state = source_state.model_copy(deep=True)
        route_state.params["policy_brief"] = _policy_brief().model_dump(mode="json")

        with monkeypatch.context() as route_probe:
            route_probe.setattr(
                runtime_request_module, "ensure_policy_candidate_ref", _capture_candidate
            )
            with pytest.raises(_CandidateResolverReached):
                resolve_policy_runtime_request(fresh_ctx, source_state)
        assert route_selections.pop() == expected

        def _always_policy_mode(_state: ExperimentState) -> bool:
            return True

        def _always_brief_required(_readiness: object) -> bool:
            return True

        def _parsed_runner_model(_value: object, _model_type: type[object]) -> object:
            from types import SimpleNamespace

            return SimpleNamespace(
                promotion_decision=SimpleNamespace(promoted=True),
            )

        def _readiness_for_route(
            _ctx: ExecutionContext,
            _state: ExperimentState,
            _readiness_ref: ArtifactRef | None,
        ) -> DecisionReadinessContract:
            return _readiness_contract()

        for caller_module, caller_node in (
            (translation_module, RunPolicyTranslationNode()),
            (compliance_module, RunTranslatorComplianceNode()),
        ):
            with monkeypatch.context() as route_probe:
                route_probe.setattr(caller_module, "_is_policy_mode", _always_policy_mode)
                route_probe.setattr(
                    caller_module, "_resolve_readiness_contract", _readiness_for_route
                )
                route_probe.setattr(caller_module, "_brief_required", _always_brief_required)
                route_probe.setattr(caller_module, "_parse_model", _parsed_runner_model)
                route_probe.setattr(caller_module, "_policy_build_input", _capture_candidate)
                outcome = caller_node.execute(fresh_ctx, route_state)
            assert outcome.status == "skip"
            assert any(
                event.attrs.get("reason") == "policy_promotion_result_absent"
                for event in outcome.events
            )
            assert not route_selections
        phase3_candidate = phase3_resolve_candidate(fresh_ctx, source_state)
        assert phase3_candidate is not None
        assert phase3_candidate.candidate_id == expected[0]
        assert selected[-1] == expected

        # The generic trace can be removed without changing the recomputed selection.
        trace_path = run.trace_path
        assert trace_path is not None
        trace_records = [
            TraceRecord.model_validate_json(line)
            for line in trace_path.read_bytes().splitlines()
            if line.strip()
        ]
        assert any(record.event == "RUNTIME_PARAMETER_SELECTED" for record in trace_records)
        retained = [
            record.model_dump_json().encode("utf-8")
            for record in trace_records
            if record.event != "RUNTIME_PARAMETER_SELECTED"
        ]
        trace_path.write_bytes(b"\n".join(retained) + b"\n")
        candidate_after_trace_removal, ref_after_trace_removal = build_resolve_candidate(
            fresh_ctx,
            source_state,
        )
        assert candidate_after_trace_removal is not None
        assert (candidate_after_trace_removal.candidate_id, ref_after_trace_removal) == expected

        # Duplicate owner records are ambiguous and must not select a convenient match.
        with monkeypatch.context() as duplicate_probe:
            duplicate_probe.setattr(
                RunContext,
                "read_runtime_invocation_attempts",
                lambda _run, exact=attempt: [exact, exact],
            )
            with pytest.raises(
                ValueError,
                match="runtime_candidate_invocation_basis_not_owner_linked",
            ):
                build_resolve_candidate(fresh_ctx, source_state)


def test_engine_accepted_output_bundle_retains_the_exact_candidate_source(
    execution_context: ExecutionContext,
    minimal_state: ExperimentState,
    cas_store: FileSystemCAS,
) -> None:
    """The completed engine attempt joins its exact candidate to the persisted bundle."""
    import logging

    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.scientist.nodes.builtins.decide.build_policy_output_bundle import (
        BuildPolicyOutputBundleNode,
    )
    from polisyos.scientist.nodes.builtins.state_keys import (
        ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF,
        ARTIFACT_POLICY_OUTPUT_BUNDLE_REF,
        ARTIFACT_WELFARE_BUNDLE_REF,
    )
    from polisyos.scientist.orchestration.engine.context import (
        ExecutionContext,
        _EngineInvocationBinding,
    )
    from polisyos.scientist.orchestration.engine.executor import WorkflowExecutor
    from polisyos.scientist.orchestration.engine.registry import NodeRegistry
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec
    from polisyos.scientist.policy_design.output import load_replayable_audit_bundle
    from polisyos.scientist.policy_design.schema import persist_policy_candidate_schema

    registry_bundle_ref = build_default_registry_bundle(
        cas_store,
        return_selected_profile=True,
    ).bundle_ref
    run = RunContext.start(
        store=cas_store,
        registry_bundle=registry_bundle_ref,
        run_id="R_candidate_output_origin",
    )
    execution_context = ExecutionContext(
        store=cas_store,
        run=run,
        logger=logging.getLogger("test.candidate-output-origin"),
    )
    candidate = _candidate()
    expected_candidate_id = candidate.candidate_id
    selected_ref = persist_policy_candidate_schema(
        cas_store,
        candidate,
        return_selected_profile=True,
    )
    forged_candidate = candidate.model_copy(update={"candidate_id": "forged_candidate_b"})
    forged_ref = persist_policy_candidate_schema(
        cas_store,
        forged_candidate,
        return_selected_profile=True,
    )
    execution_context.run.emit(
        "runtime.parameters",
        "RUNTIME_PARAMETER_SELECTED",
        outputs=[forged_ref],
    )
    welfare_ref, ambiguity_ref = _phase3_ready_refs(cas_store)
    state = minimal_state.model_copy(
        update={"run_id": run.run_manifest.run_id},
        deep=True,
    )
    state.inputs["registry_bundle_ref"] = registry_bundle_ref
    state.params.update(
        {
            "workflow_id": "scientist_policy_design",
            "policy_mode": True,
            "policy_candidate_ref": selected_ref.model_dump(mode="json"),
            "policy_evaluation": _evaluation_vector(candidate).model_dump(mode="json"),
            "decision_readiness_contract": _readiness_contract().model_dump(mode="json"),
            "policy_brief": _policy_brief().model_dump(mode="json"),
            "translator_compliance": _translator_compliance().model_dump(mode="json"),
            "judge_verdict": _passing_judge_verdict(),
        }
    )
    state.artifacts_index[ARTIFACT_WELFARE_BUNDLE_REF] = welfare_ref
    state.artifacts_index[ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF] = ambiguity_ref

    node = BuildPolicyOutputBundleNode()
    registry = NodeRegistry()
    registry.register(node)
    workflow = WorkflowSpec(
        workflow_id="candidate_output_origin_probe",
        nodes=[NodeInvocation(alias="build_bundle", node_id=node.spec.metadata.component_id)],
    )
    WorkflowExecutor(_claim_capable_context(execution_context), registry).execute(
        workflow,
        state,
    )
    attempts = execution_context.run.read_runtime_invocation_attempts()
    matching = [attempt for attempt in attempts if attempt.basis.node_alias == "build_bundle"]
    assert len(matching) == 1
    attempt = matching[0]
    assert attempt.outcome is not None and attempt.outcome.status == "ok"
    assert attempt.outcome.output_refs
    assert attempt.outcome.outcome_state_ref is not None
    outcome_state = ExperimentState.model_validate(
        from_canonical_bytes(cas_store.get_bytes(attempt.outcome.outcome_state_ref))
    )
    bundle_ref = outcome_state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF]
    assert bundle_ref in attempt.outcome.output_refs
    bundle = load_policy_artifact_bundle(cas_store, bundle_ref)
    audit = load_replayable_audit_bundle(cas_store, bundle.replayable_audit_bundle_ref)
    assert audit.candidate_ref == selected_ref

    builder_output_refs = (
        bundle_ref,
        bundle.policy_frontier_report_ref,
        bundle.champion_policy_dossier_ref,
        bundle.policy_brief_ref,
        bundle.constraint_satisfaction_report_ref,
        bundle.subgroup_impact_report_ref,
        bundle.uncertainty_report_ref,
        bundle.transportability_report_ref,
        bundle.governance_gate_packet_ref,
        bundle.implementation_plan_ref,
        bundle.rejected_alternatives_summary_ref,
        bundle.replayable_audit_bundle_ref,
        bundle.claims_ref,
    )
    for output_ref in builder_output_refs:
        if output_ref is None:
            continue
        output_manifest = cas_store.get_manifest(output_ref)
        candidate_inputs = [item for item in output_manifest.inputs if item.role == "candidate"]
        assert len(candidate_inputs) == 1, output_ref.kind
        assert candidate_inputs[0].artifact_id == selected_ref.artifact_id, output_ref.kind
        assert (
            candidate_inputs[0].manifest_profile_sha256 == selected_ref.manifest_profile_sha256
        ), output_ref.kind

    basis_state = ExperimentState.model_validate(
        from_canonical_bytes(cas_store.get_bytes(attempt.basis.input_state_ref))
    )
    fresh_ctx = ExecutionContext(
        store=cas_store,
        run=execution_context.run,
        logger=execution_context.logger,
        _engine_invocation=_EngineInvocationBinding(
            run_id=execution_context.run.run_manifest.run_id,
            attempt_id=attempt.basis.attempt_id,
            basis_ref=attempt.basis_ref,
            require_successful_completion=True,
        ),
    )
    resolved_candidate, candidate_ref = _resolve_candidate(fresh_ctx, basis_state)
    assert resolved_candidate is not None
    assert resolved_candidate.candidate_id == expected_candidate_id
    assert audit.candidate_ref == selected_ref and candidate_ref == selected_ref


def test_translator_cache_key_includes_the_candidate_source_before_reuse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cache hit must not reuse candidate A's compliance after the input changes to B."""
    import logging
    from types import SimpleNamespace

    from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.core.trace.record import TraceRecord
    from polisyos.scientist.nodes.builtins.decide.run_translator_compliance import (
        RunTranslatorComplianceNode,
        TranslatorComplianceResult,
    )
    from polisyos.scientist.orchestration.engine.context import (
        ExecutionContext,
    )
    from polisyos.scientist.orchestration.engine.executor import WorkflowExecutor
    from polisyos.scientist.orchestration.engine.protocol import NodeOutcome, NodeSpec
    from polisyos.scientist.orchestration.engine.registry import NodeRegistry
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.orchestration.engine.state_branching import branch_state
    from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec
    from polisyos.scientist.policy_design.output import (
        ConstraintSatisfactionReport,
        SubgroupImpactReport,
        UncertaintyReport,
        load_translator_compliance_diagnostic_report,
    )
    from polisyos.scientist.policy_design.schema import persist_policy_candidate_schema

    store = FileSystemCAS(tmp_path)
    registry_bundle_ref = build_default_registry_bundle(
        store, return_selected_profile=True
    ).bundle_ref
    run = RunContext.start(
        store=store,
        registry_bundle=registry_bundle_ref,
        run_id="R_candidate_cache_origin",
    )
    base_ctx = ExecutionContext(
        store=store,
        run=run,
        logger=logging.getLogger("test.candidate-cache-origin"),
    )
    ctx = _claim_capable_context(base_ctx)
    candidate_a = _candidate().model_copy(update={"candidate_id": "cache_candidate_a"})
    candidate_b = _candidate().model_copy(update={"candidate_id": "cache_candidate_b"})
    ref_a = persist_policy_candidate_schema(store, candidate_a, return_selected_profile=True)
    ref_b = persist_policy_candidate_schema(store, candidate_b, return_selected_profile=True)
    brief = _policy_brief()
    readiness = _readiness_contract()
    promotion = SimpleNamespace(
        promotion_decision=SimpleNamespace(promoted=True),
        readiness_ref=None,
        judge_verdict=None,
    )
    evaluated_candidates: list[str] = []
    prior_translator_projection: dict[str, object] = {}
    builder = SimpleNamespace(
        _build_constraint_report=lambda source: ConstraintSatisfactionReport(
            candidate_id=source.candidate.candidate_id, feasible=True
        ),
        _build_subgroup_report=lambda source: SubgroupImpactReport(
            candidate_id=source.candidate.candidate_id
        ),
        _build_uncertainty_report=lambda source: UncertaintyReport(
            candidate_id=source.candidate.candidate_id,
            readiness_level=readiness.readiness_level.value,
        ),
        _build_transportability_report=lambda _source: object(),
        _build_governance_gate_packet=lambda _source: object(),
        _build_implementation_plan=lambda _source: object(),
        _build_dossier=lambda *, source, **_kwargs: SimpleNamespace(
            candidate_id=source.candidate.candidate_id
        ),
    )

    class CandidateSourceSwitchNode:
        def __init__(self) -> None:
            self._spec = NodeSpec(
                metadata=ComponentMetadata(
                    component_id=ComponentId.parse("scientist.node_candidate_source_switch@1.0.0"),
                    kind=ComponentKind.SCIENTIST_NODE,
                    abi_targets={"world_abi": "1.x"},
                    display_name="Candidate Source Switch",
                    description="Changes only the selected candidate artifact input.",
                    capabilities=Capability.SCIENTIST_NODE,
                ),
                state_reads=["params.policy_candidate_ref"],
                state_writes=["params.policy_candidate_ref"],
            )

        @property
        def spec(self) -> NodeSpec:
            return self._spec

        def execute(self, _ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
            prior_translator_projection["had_compliance"] = "translator_compliance" in state.params
            if "translator_compliance" in state.params:
                prior_translator_projection["compliance"] = state.params["translator_compliance"]
            prior_translator_projection["had_history"] = (
                "reported_policy_promotion_history" in state.params
            )
            if "reported_policy_promotion_history" in state.params:
                prior_translator_projection["history"] = state.params[
                    "reported_policy_promotion_history"
                ]
            next_state = branch_state(state, write_paths=self._spec.state_writes).state
            next_state.params["policy_candidate_ref"] = ref_b.model_dump(mode="json")
            return NodeOutcome(status="ok", state=next_state)

    class RestoreTranslatorProjectionNode:
        def __init__(self) -> None:
            self._spec = NodeSpec(
                metadata=ComponentMetadata(
                    component_id=ComponentId.parse(
                        "scientist.node_restore_translator_projection@1.0.0"
                    ),
                    kind=ComponentKind.SCIENTIST_NODE,
                    abi_targets={"world_abi": "1.x"},
                    display_name="Restore Translator Projection",
                    description="Restores the exact input projection for a bounded cache replay.",
                    capabilities=Capability.SCIENTIST_NODE,
                ),
                state_reads=[
                    "params.translator_compliance",
                    "params.reported_policy_promotion_history",
                ],
                state_writes=[
                    "params.translator_compliance",
                    "params.reported_policy_promotion_history",
                ],
            )

        @property
        def spec(self) -> NodeSpec:
            return self._spec

        def execute(self, _ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
            next_state = branch_state(state, write_paths=self._spec.state_writes).state
            if prior_translator_projection.get("had_compliance"):
                next_state.params["translator_compliance"] = prior_translator_projection[
                    "compliance"
                ]
            else:
                next_state.params.pop("translator_compliance", None)
            if prior_translator_projection.get("had_history"):
                next_state.params["reported_policy_promotion_history"] = (
                    prior_translator_projection["history"]
                )
            else:
                next_state.params.pop("reported_policy_promotion_history", None)
            return NodeOutcome(status="ok", state=next_state)

    compliance_node = RunTranslatorComplianceNode()
    restore_node = RestoreTranslatorProjectionNode()
    switch_node = CandidateSourceSwitchNode()
    registry = NodeRegistry()
    registry.register(compliance_node)
    registry.register(switch_node)
    registry.register(restore_node)
    state = ExperimentState(
        run_id=run.run_manifest.run_id,
        inputs={"registry_bundle_ref": registry_bundle_ref},
        params={
            "workflow_id": "scientist_policy_design",
            "policy_mode": True,
            "policy_candidate_ref": ref_a.model_dump(mode="json"),
            "policy_brief": brief.model_dump(mode="json"),
            "policy_promotion_result": {"promotion_decision": {"promoted": True}},
        },
    )
    workflow = WorkflowSpec(
        workflow_id="candidate_cache_origin_probe",
        nodes=[
            NodeInvocation(
                alias="compliance_a",
                node_id=compliance_node.spec.metadata.component_id,
            ),
            NodeInvocation(
                alias="switch_candidate",
                node_id=switch_node.spec.metadata.component_id,
                depends_on=["compliance_a"],
            ),
            NodeInvocation(
                alias="compliance_b",
                node_id=compliance_node.spec.metadata.component_id,
                depends_on=["switch_candidate"],
            ),
            NodeInvocation(
                alias="restore_translator_projection",
                node_id=restore_node.spec.metadata.component_id,
                depends_on=["compliance_b"],
            ),
            NodeInvocation(
                alias="compliance_b_cached",
                node_id=compliance_node.spec.metadata.component_id,
                depends_on=["restore_translator_projection"],
            ),
        ],
    )

    from unittest.mock import patch

    def build_input(_ctx, _state, candidate, candidate_ref, _readiness, _promotion):
        return SimpleNamespace(candidate=candidate, candidate_ref=candidate_ref)

    def evaluate(_brief, *, dossier, **_kwargs):
        evaluated_candidates.append(dossier.candidate_id)
        return TranslatorComplianceResult(
            passed=True,
            metadata={"candidate_id": dossier.candidate_id},
        )

    with (
        patch(
            "polisyos.scientist.nodes.builtins.decide.run_translator_compliance._resolve_current_policy_promotion_result",
            return_value=(promotion, None),
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.run_translator_compliance._resolve_readiness_contract",
            return_value=readiness,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.run_translator_compliance._brief_required",
            return_value=True,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.run_translator_compliance._parse_model",
            side_effect=[brief, brief],
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.run_translator_compliance._policy_build_input",
            side_effect=build_input,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.run_translator_compliance.PolicyArtifactBuilder",
            return_value=builder,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.run_translator_compliance.TranslatorCompliancePass.evaluate",
            side_effect=evaluate,
        ),
    ):
        result = WorkflowExecutor(ctx, registry).execute(workflow, state)

    attempts = run.read_runtime_invocation_attempts()
    compliance_attempts = [
        attempt for attempt in attempts if attempt.basis.node_alias.startswith("compliance_")
    ]
    assert [attempt.basis.node_alias for attempt in compliance_attempts] == [
        "compliance_a",
        "compliance_b",
    ]
    assert evaluated_candidates == ["cache_candidate_a", "cache_candidate_b"]
    assert result.state.params["policy_candidate_ref"] == ref_b.model_dump(mode="json")
    compliance_value = result.state.params.get("translator_compliance")
    assert isinstance(compliance_value, dict)
    metadata = compliance_value.get("metadata")
    assert isinstance(metadata, dict)
    assert metadata.get("candidate_id") == "cache_candidate_b"
    diagnostic = load_translator_compliance_diagnostic_report(
        store, result.state.reports_index["translator_compliance_diagnostic_ref"]
    )
    assert diagnostic.candidate == candidate_b
    assert diagnostic.source_refs["candidate"] == ref_b
    trace_path = run.trace_path
    assert trace_path is not None
    trace_records = [
        TraceRecord.model_validate_json(line)
        for line in trace_path.read_bytes().splitlines()
        if line.strip()
    ]
    assert not any(
        record.phase == "scientist.node.compliance_b" and record.event == "NODE_CACHE_HIT"
        for record in trace_records
    )
    assert any(
        record.phase == "scientist.node.compliance_b_cached" and record.event == "NODE_CACHE_HIT"
        for record in trace_records
    )
    assert not any(attempt.basis.node_alias == "compliance_b_cached" for attempt in attempts)


def test_candidate_selector_state_reads_bind_every_shared_cache_key(tmp_path: Path) -> None:
    """Each runtime source selector changes cache identity at all four consumers."""
    from polisyos.core.artifacts.manifest import InputRef
    from polisyos.scientist.nodes.builtins.decide.run_policy_blueprint_runtime import (
        RunPolicyBlueprintRuntimeNode,
    )
    from polisyos.scientist.nodes.builtins.decide.run_policy_translation import (
        RunPolicyTranslationNode,
    )
    from polisyos.scientist.nodes.builtins.decide.run_translator_compliance import (
        RunTranslatorComplianceNode,
    )
    from polisyos.scientist.orchestration.engine.idempotency import compute_idempotency_key
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.policy_design.schema import persist_policy_candidate_schema

    store = FileSystemCAS(tmp_path)
    candidate_a = _candidate().model_copy(update={"candidate_id": "cache_selector_a"})
    candidate_b = _candidate().model_copy(update={"candidate_id": "cache_selector_b"})
    ref_a = persist_policy_candidate_schema(store, candidate_a, return_selected_profile=True)
    ref_b = persist_policy_candidate_schema(store, candidate_b, return_selected_profile=True)
    anchor_ref = store.put_json(
        {"anchor": "candidate-trinity-profile"},
        PutOptions(kind="test.candidate_anchor", media_type="application/json"),
    )
    trinity_options = PutOptions(
        kind=TrinityBundle.ARTIFACT_KIND,
        media_type=TrinityBundle.ARTIFACT_MEDIA_TYPE,
        schema=SchemaInfo(
            name=TrinityBundle.ARTIFACT_SCHEMA_NAME,
            version=TrinityBundle.ARTIFACT_SCHEMA_VERSION,
        ),
    )
    trinity_a = store.put_json(_bundle(), trinity_options, return_selected_profile=True)
    trinity_b = store.put_json(
        _bundle(),
        PutOptions(
            kind=TrinityBundle.ARTIFACT_KIND,
            media_type=TrinityBundle.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=TrinityBundle.ARTIFACT_SCHEMA_NAME,
                version=TrinityBundle.ARTIFACT_SCHEMA_VERSION,
            ),
            inputs=[InputRef(artifact_id=anchor_ref.artifact_id, role="basis")],
        ),
        return_selected_profile=True,
    )
    assert trinity_a.artifact_id == trinity_b.artifact_id
    assert trinity_a.manifest_profile_sha256 != trinity_b.manifest_profile_sha256

    def selected_state(params: dict[str, object], inputs: dict[str, object]) -> ExperimentState:
        return ExperimentState(run_id="R_candidate_cache_selectors", params=params, inputs=inputs)

    selector_pairs = {
        "inline-schema": (
            selected_state(
                {"policy_candidate_schema": candidate_a.model_dump(mode="json")},
                {},
            ),
            selected_state(
                {"policy_candidate_schema": candidate_b.model_dump(mode="json")},
                {},
            ),
        ),
        "artifact-ref": (
            selected_state({"policy_candidate_ref": ref_a.model_dump(mode="json")}, {}),
            selected_state({"policy_candidate_ref": ref_b.model_dump(mode="json")}, {}),
        ),
        "trinity-id": (
            selected_state(
                {"policy_candidate_id": "trinity_candidate_a"},
                {INPUT_TRINITY_BUNDLE_REF: trinity_a},
            ),
            selected_state(
                {"policy_candidate_id": "trinity_candidate_b"},
                {INPUT_TRINITY_BUNDLE_REF: trinity_a},
            ),
        ),
        "trinity-full-ref": (
            selected_state(
                {"policy_candidate_id": "trinity_candidate"},
                {INPUT_TRINITY_BUNDLE_REF: trinity_a},
            ),
            selected_state(
                {"policy_candidate_id": "trinity_candidate"},
                {INPUT_TRINITY_BUNDLE_REF: trinity_b},
            ),
        ),
    }
    nodes = (
        BuildPolicyOutputBundleNode(),
        RunPolicyTranslationNode(),
        RunTranslatorComplianceNode(),
        RunPolicyBlueprintRuntimeNode(),
    )
    for node in nodes:
        for selector, (source_a, source_b) in selector_pairs.items():
            assert compute_idempotency_key(node.spec, source_a) != compute_idempotency_key(
                node.spec, source_b
            ), (str(node.spec.metadata.component_id), selector)


@pytest.mark.parametrize("interruption", ["cancel", "timeout"])
def test_interrupted_async_attempt_retains_input_but_not_successful_binding(
    tmp_path: Path, interruption: str
) -> None:
    """Cancelled or timed-out attempts remain source attempts, not successful outputs."""
    import asyncio
    import logging
    from uuid import uuid4

    from polisyos.core.components import Capability, ComponentId, ComponentKind, ComponentMetadata
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.core.run.context import RunContext
    from polisyos.scientist.nodes.builtins.decide.build_policy_output_bundle import (
        _resolve_candidate,
    )
    from polisyos.scientist.orchestration.engine.async_executor import AsyncWorkflowExecutor
    from polisyos.scientist.orchestration.engine.context import (
        ExecutionContext,
        _EngineInvocationBinding,
    )
    from polisyos.scientist.orchestration.engine.protocol import NodeOutcome, NodeSpec
    from polisyos.scientist.orchestration.engine.registry import NodeRegistry
    from polisyos.scientist.orchestration.engine.state import ExperimentState
    from polisyos.scientist.orchestration.engine.workflow_spec import NodeInvocation, WorkflowSpec
    from polisyos.scientist.policy_design.schema import persist_policy_candidate_schema

    async def exercise() -> None:
        store = FileSystemCAS(tmp_path / interruption)
        bundle_ref = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
        run_id = f"R_candidate_interrupted_{interruption}_{uuid4().hex[:8]}"
        run = RunContext.start(store=store, registry_bundle=bundle_ref, run_id=run_id)
        ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger(run_id))
        candidate = _candidate().model_copy(update={"candidate_id": f"candidate_{interruption}"})
        candidate_ref = persist_policy_candidate_schema(
            store, candidate, return_selected_profile=True
        )
        started = asyncio.Event()
        component_id = ComponentId.parse("scientist.node_candidate_interruption_probe@1.0.0")

        class WaitingCandidateNode:
            _spec = NodeSpec(
                metadata=ComponentMetadata(
                    component_id=component_id,
                    kind=ComponentKind.SCIENTIST_NODE,
                    abi_targets={"world_abi": "1.x"},
                    display_name="Candidate Interruption Probe",
                    description="Stops after the engine captures the exact input basis.",
                    capabilities=Capability.SCIENTIST_NODE,
                )
            )

            @property
            def spec(self) -> NodeSpec:
                return self._spec

            def execute(self, _ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
                return NodeOutcome(status="fail", state=state)

            async def execute_async(
                self, _ctx: ExecutionContext, state: ExperimentState
            ) -> NodeOutcome:
                started.set()
                await asyncio.Event().wait()
                return NodeOutcome(status="ok", state=state)

        node = WaitingCandidateNode()
        registry = NodeRegistry()
        registry.register(node)
        invocation = NodeInvocation(
            alias="resolve",
            node_id=component_id,
            timeout_s=1.0 if interruption == "timeout" else None,
        )
        workflow = WorkflowSpec(workflow_id="candidate_interruption_probe", nodes=[invocation])
        state = ExperimentState(
            run_id=run_id,
            params={"policy_candidate_ref": candidate_ref.model_dump(mode="json")},
        )
        task = asyncio.create_task(AsyncWorkflowExecutor(ctx, registry).execute(workflow, state))
        await asyncio.wait_for(started.wait(), timeout=3.0)
        if interruption == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await asyncio.wait_for(task, timeout=3.0)
            assert result.report.status == "fail"

        attempts = run.read_runtime_invocation_attempts()
        matching = [attempt for attempt in attempts if attempt.basis.node_alias == "resolve"]
        assert len(matching) == 1
        attempt = matching[0]
        assert attempt.outcome is not None
        assert attempt.outcome.status == "unknown"
        assert attempt.outcome.outcome_state_ref is None
        source_state = ExperimentState.model_validate(
            from_canonical_bytes(store.get_bytes(attempt.basis.input_state_ref))
        )
        bound_ctx = ExecutionContext(
            store=store,
            run=run,
            logger=logging.getLogger(f"{run_id}.bound"),
            _engine_invocation=_EngineInvocationBinding(
                run_id=run_id,
                attempt_id=attempt.basis.attempt_id,
                basis_ref=attempt.basis_ref,
            ),
        )
        resolved, resolved_ref = _resolve_candidate(bound_ctx, source_state)
        assert resolved is not None
        assert resolved.candidate_id == candidate.candidate_id
        assert resolved_ref == candidate_ref
        success_required_ctx = ExecutionContext(
            store=store,
            run=run,
            logger=logging.getLogger(f"{run_id}.completed-only"),
            _engine_invocation=_EngineInvocationBinding(
                run_id=run_id,
                attempt_id=attempt.basis.attempt_id,
                basis_ref=attempt.basis_ref,
                require_successful_completion=True,
            ),
        )
        with pytest.raises(ValueError, match="runtime_candidate_invocation_not_successful"):
            _resolve_candidate(success_required_ctx, source_state)

    asyncio.run(exercise())


@pytest.mark.parametrize("persisted", [False, True])
def test_promoted_policy_bundle_requires_protected_owner_receipt(
    cas_store: FileSystemCAS, persisted: bool
) -> None:
    from polisyos.scientist.methods.autotune.models import PromotionDecision
    from polisyos.scientist.methods.search.judge_stack import JudgeVerdict, PolicyPromotionResult
    from polisyos.scientist.policy_design.output import (
        PolicyArtifactBuilder,
        PolicyArtifactBuildInput,
    )
    from polisyos.scientist.policy_design.schema import persist_policy_candidate_schema

    candidate = _candidate()
    source = PolicyArtifactBuildInput(
        candidate=candidate,
        candidate_hash=candidate.candidate_hash(),
        candidate_ref=(
            persist_policy_candidate_schema(cas_store, candidate, return_selected_profile=True)
            if persisted
            else None
        ),
        promotion_result=PolicyPromotionResult(
            judge_verdict=JudgeVerdict.model_validate(_passing_judge_verdict()),
            readiness_contract=_readiness_contract(),
            promotion_decision=PromotionDecision(
                loop_id="policy_mode", promoted=True, reason="caller supplied"
            ),
        ),
    )
    with pytest.raises(
        ValueError,
        match="policy_promotion_owner_receipt_not_established",
    ):
        PolicyArtifactBuilder()._validate_contract_bound_source(cas_store, source)


def test_direct_policy_cache_and_packet_intake_reproject_stale_current_state(
    execution_context: ExecutionContext,
    minimal_state: ExperimentState,
    cas_store: FileSystemCAS,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cached candidate output and its packet consumer never retain stale current refs."""
    from polisyos.scientist.methods.autotune.models import PromotionDecision
    from polisyos.scientist.methods.search.judge_stack import (
        JudgeVerdict,
        PolicyPromotionResult,
        persist_judge_verdict,
    )
    from polisyos.scientist.methods.search.readiness import (
        persist_decision_readiness_contract,
    )

    _bundle_module = importlib.import_module(
        "polisyos.scientist.nodes.builtins.decide.build_policy_output_bundle"
    )
    from polisyos.scientist.nodes.builtins.state_keys import (
        ARTIFACT_DECISION_READINESS_CONTRACT_REF,
        ARTIFACT_JUDGE_VERDICT_REF,
    )
    from polisyos.scientist.validation.phase5_preflight import (
        reissue_phase5_artifact_preflight as real_phase5_preflight,
    )

    candidate = _candidate()
    welfare_ref, ambiguity_ref = _phase3_ready_refs(cas_store)
    source_state = minimal_state.model_copy(deep=True)
    source_state.params.update(
        {
            "workflow_id": "scientist_policy_design",
            "policy_mode": True,
            "policy_candidate_schema": candidate.model_dump(mode="json"),
            "policy_evaluation": _evaluation_vector(candidate).model_dump(mode="json"),
        }
    )
    source_state.artifacts_index[ARTIFACT_WELFARE_BUNDLE_REF] = welfare_ref
    source_state.artifacts_index[ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF] = ambiguity_ref
    source_state.inputs[INPUT_TRINITY_BUNDLE_REF] = cas_store.put_json(
        _bundle(),
        PutOptions(
            kind="ir.trinity_bundle",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.TrinityBundle", version="1.0"),
        ),
    )
    source_state.inputs[INPUT_DATA_SNAPSHOT_REF] = cas_store.put_json(
        {"data_ref": None},
        PutOptions(kind="fabric.data_snapshot", media_type="application/json"),
    )
    claim_context = _claim_capable_context(execution_context)
    projected_source = _bundle_module.project_policy_promotion_state(
        source_state,
        ctx=claim_context,
        branch_write_paths=_bundle_module._SPEC.state_writes,
    )
    from polisyos.scientist.policy_design.phase3 import resolve_phase3_gate

    phase3_gate = resolve_phase3_gate(claim_context, projected_source, candidate=candidate)
    assert phase3_gate.gate_passed
    cached_ref = PolicyArtifactBuilder().build(
        cas_store,
        PolicyArtifactBuildInput(
            loop_id=projected_source.run_id,
            run_id=projected_source.run_id,
            candidate=candidate,
            candidate_hash=candidate.candidate_hash(),
            evaluation_vector=_evaluation_vector(candidate),
            phase3_gate=phase3_gate,
            runtime_input_refs=dict(projected_source.inputs),
            runtime_artifacts_index=_bundle_module._snapshot_policy_runtime_artifacts_index(
                projected_source.artifacts_index,
                current_promotion_result=None,
            ),
            runtime_reports_index=dict(projected_source.reports_index),
            runtime_params_snapshot=_bundle_module._snapshot_policy_runtime_params(
                projected_source.params,
                current_promotion_result=None,
            ),
            execution_profile=projected_source.execution_profile,
            metadata={
                "workflow_id": "scientist_policy_design",
                "research_dag_status": "legacy_missing",
            },
        ),
        claim_owner=claim_context.claim_ledger_owner,
    )
    cached_ref = ArtifactRef.model_validate(cached_ref.model_dump(mode="json"))
    source_state.policy_output_bundle_ref = cached_ref
    source_state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF] = cached_ref
    cached_bundle = load_policy_artifact_bundle(cas_store, cached_ref)
    assert cached_bundle.decision_readiness_contract_ref is None

    stale_state = source_state.model_copy(deep=True)
    stale_result = PolicyPromotionResult(
        judge_verdict=JudgeVerdict.model_validate(_passing_judge_verdict()),
        readiness_contract=_readiness_contract(),
        promotion_decision=PromotionDecision(
            loop_id="stale-current-state",
            promoted=True,
            reason="caller supplied",
        ),
    )
    stale_readiness_ref = persist_decision_readiness_contract(cas_store, _readiness_contract())
    stale_judge_ref = persist_judge_verdict(
        cas_store, JudgeVerdict.model_validate(_passing_judge_verdict())
    )
    stale_state.params.update(
        {
            "policy_promotion_result": stale_result.model_dump(mode="json"),
            "policy_promotion_projection_status": {
                "status": "available",
                "authority_status": "verified",
                "owner_receipt_ref": stale_judge_ref.model_dump(mode="json"),
            },
            "judge_verdict": _passing_judge_verdict(),
            "decision_readiness_contract": _readiness_contract().model_dump(mode="json"),
            "promotion_decision": {"promoted": True, "reason": "caller supplied"},
        }
    )
    stale_state.artifacts_index[ARTIFACT_DECISION_READINESS_CONTRACT_REF] = stale_readiness_ref
    stale_state.artifacts_index[ARTIFACT_JUDGE_VERDICT_REF] = stale_judge_ref
    stale_state_bytes = cas_store.get_bytes(stale_readiness_ref.artifact_id)
    phase5_inputs: list[tuple[object, object, object]] = []

    def _capture_phase5(ctx, state, request, *, previous_ref=None):
        phase5_inputs.append(
            (
                dict(state.params),
                dict(state.artifacts_index),
                request,
            )
        )
        return real_phase5_preflight(ctx, state, request, previous_ref=previous_ref)

    monkeypatch.setattr(_bundle_module, "reissue_phase5_artifact_preflight", _capture_phase5)
    rebuilt = BuildPolicyOutputBundleNode().execute(
        _claim_capable_context(execution_context), stale_state
    )
    assert rebuilt.status == "ok", rebuilt.error
    assert phase5_inputs == []
    assert any(
        event.code == "policy_output_bundle.candidate_only_reused"
        and event.attrs["publication_authorization"] == "not_established"
        for event in rebuilt.events
    )
    assert rebuilt.state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF] == cached_ref
    assert ARTIFACT_DECISION_READINESS_CONTRACT_REF not in rebuilt.state.artifacts_index
    assert rebuilt.state.params["policy_promotion_projection_status"]["status"] == ("reported_only")
    assert any(
        item.get("params", {}).get("policy_promotion_result")
        == stale_result.model_dump(mode="json")
        for item in rebuilt.state.params["reported_policy_promotion_history"]
        if isinstance(item, dict)
    )
    rebuilt_bundle_ref = rebuilt.state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF]
    rebuilt_bundle = load_policy_artifact_bundle(cas_store, rebuilt_bundle_ref)
    rebuilt_audit = load_replayable_audit_bundle(
        cas_store, rebuilt_bundle.replayable_audit_bundle_ref
    )
    assert rebuilt_bundle.decision_readiness_contract_ref is None
    assert rebuilt_bundle.metadata["judge_composite_decision"] is None
    assert ARTIFACT_DECISION_READINESS_CONTRACT_REF not in (
        rebuilt_audit.runtime_artifacts_index or {}
    )
    assert cas_store.get_bytes(stale_readiness_ref.artifact_id) == stale_state_bytes

    packet_state = rebuilt.state.model_copy(deep=True)
    packet_state.params.update(
        {
            "policy_promotion_result": stale_result.model_dump(mode="json"),
            "judge_verdict": _passing_judge_verdict(),
            "decision_readiness_contract": _readiness_contract().model_dump(mode="json"),
        }
    )
    packet_state.artifacts_index[ARTIFACT_DECISION_READINESS_CONTRACT_REF] = stale_readiness_ref
    packet_state.artifacts_index[ARTIFACT_JUDGE_VERDICT_REF] = stale_judge_ref
    packet_module = importlib.import_module(
        "polisyos.scientist.nodes.builtins.decide.decision_packet.builder"
    )
    real_packet_request = packet_module._build_decision_packet_request
    packet_intakes: list[ExperimentState] = []

    def _capture_packet_request(ctx, state):
        packet_intakes.append(state)
        return real_packet_request(ctx, state)

    monkeypatch.setattr(packet_module, "_build_decision_packet_request", _capture_packet_request)
    packet = BuildDecisionPacketNode().execute(
        _claim_capable_context(execution_context), packet_state
    )
    assert packet.status == "ok", packet.error
    assert len(packet_intakes) == 1
    packet_intake = packet_intakes[0]
    assert not {
        "policy_promotion_result",
        "judge_verdict",
        "decision_readiness_contract",
    }.intersection(packet_intake.params)
    assert ARTIFACT_DECISION_READINESS_CONTRACT_REF not in packet_intake.artifacts_index
    assert packet_intake.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF] == rebuilt_bundle_ref
    assert packet_intake.artifacts_index.get(ARTIFACT_JUDGE_VERDICT_REF) != stale_judge_ref
    packet_payload = from_canonical_bytes(cas_store.get_bytes(packet.artifacts[0].artifact_id))
    packet_bundle = packet_payload.get("policy_output_bundle")
    assert isinstance(packet_bundle, dict)
    assert packet_bundle["decision_readiness_contract_ref"] is None
    assert ARTIFACT_DECISION_READINESS_CONTRACT_REF not in packet.state.artifacts_index

    from polisyos.scientist.nodes.builtins.decide.build_verified_policy_report import (
        BuildVerifiedPolicyReportNode,
    )
    from polisyos.scientist.nodes.builtins.decide.run_policy_translation import (
        RunPolicyTranslationNode,
    )
    from polisyos.scientist.nodes.builtins.decide.run_translator_compliance import (
        RunTranslatorComplianceNode,
    )

    for sibling in (RunPolicyTranslationNode(), RunTranslatorComplianceNode()):
        sibling_outcome = sibling.execute(_claim_capable_context(execution_context), packet_state)
        assert sibling_outcome.status == "skip"
        assert sibling_outcome.state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF] == (
            rebuilt_bundle_ref
        )
        assert ARTIFACT_DECISION_READINESS_CONTRACT_REF not in (
            sibling_outcome.state.artifacts_index
        )
        assert "policy_promotion_result" not in sibling_outcome.state.params

    verified_outcome = BuildVerifiedPolicyReportNode().execute(
        _claim_capable_context(execution_context), packet_state
    )
    assert verified_outcome.status == "skip"
    assert ARTIFACT_DECISION_READINESS_CONTRACT_REF not in verified_outcome.state.artifacts_index
    assert "judge_verdict" not in verified_outcome.state.params

    governance_module = importlib.import_module(
        "polisyos.scientist.nodes.builtins.governance.run_governance"
    )
    governance_intakes: list[ExperimentState] = []

    def _capture_governance_checks(ctx, state, profile, *, pii_scan_results):
        governance_intakes.append(state)
        return governance_module._GovernanceCheckResult(
            issues=[],
            trace={"captured": True},
            pass_state={},
        )

    monkeypatch.setattr(governance_module, "_extract_pii_scan_results", lambda _ctx, _state: None)
    monkeypatch.setattr(governance_module, "_run_governance_checks", _capture_governance_checks)
    governed = governance_module.RunGovernanceNode().execute(
        _claim_capable_context(execution_context), packet_state
    )
    assert governed.status == "ok", governed.error
    assert len(governance_intakes) == 1
    governance_intake = governance_intakes[0]
    assert not {
        "policy_promotion_result",
        "judge_verdict",
        "decision_readiness_contract",
        "promotion_decision",
    }.intersection(governance_intake.params)
    assert ARTIFACT_DECISION_READINESS_CONTRACT_REF not in governance_intake.artifacts_index
    assert ARTIFACT_JUDGE_VERDICT_REF not in governance_intake.artifacts_index

    mutated_candidate = candidate.model_copy(
        update={"metadata": {**candidate.metadata, "source_mutation": "same-id-new-basis"}}
    )
    assert mutated_candidate.candidate_id == candidate.candidate_id
    assert mutated_candidate.candidate_hash() != candidate.candidate_hash()
    stale_candidate_state = packet_state.model_copy(deep=True)
    stale_candidate_state.params["policy_candidate_schema"] = mutated_candidate.model_dump(
        mode="json"
    )
    changed_packet = BuildDecisionPacketNode().execute(
        _claim_capable_context(execution_context), stale_candidate_state
    )
    assert changed_packet.status == "ok", changed_packet.error
    assert len(packet_intakes) == 2
    assert ARTIFACT_POLICY_OUTPUT_BUNDLE_REF not in packet_intakes[1].artifacts_index
    changed_payload = from_canonical_bytes(
        cas_store.get_bytes(changed_packet.artifacts[0].artifact_id)
    )
    assert "policy_output_bundle" not in changed_payload


def test_direct_policy_cache_reconciles_run_local_frontier_input_identity(
    execution_context: ExecutionContext,
    minimal_state: ExperimentState,
    cas_store: FileSystemCAS,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Candidate cache identity includes the typed source frontier role and profile."""
    from polisyos.scientist.nodes.builtins.state_keys import (
        ARTIFACT_POLICY_FRONTIER_REPORT_REF,
        ARTIFACT_POLICY_OUTPUT_BUNDLE_REF,
    )
    from polisyos.scientist.policy_design.phase3 import resolve_phase3_gate

    candidate = _candidate()
    welfare_ref, ambiguity_ref = _phase3_ready_refs(cas_store)
    source_state = minimal_state.model_copy(deep=True)
    source_state.params.update(
        {
            "workflow_id": "scientist_policy_design",
            "policy_mode": True,
            "policy_candidate_schema": candidate.model_dump(mode="json"),
            "policy_evaluation": _evaluation_vector(candidate).model_dump(mode="json"),
            "decision_readiness_contract": _readiness_contract().model_dump(mode="json"),
            "policy_brief": _policy_brief().model_dump(mode="json"),
            "translator_compliance": _translator_compliance().model_dump(mode="json"),
            "judge_verdict": _passing_judge_verdict(),
        }
    )
    source_state.artifacts_index[ARTIFACT_WELFARE_BUNDLE_REF] = welfare_ref
    source_state.artifacts_index[ARTIFACT_OPTIMIZATION_AMBIGUITY_CERTIFICATE_REF] = ambiguity_ref
    source_state.inputs[INPUT_TRINITY_BUNDLE_REF] = cas_store.put_json(
        _bundle(),
        PutOptions(
            kind="ir.trinity_bundle",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.TrinityBundle", version="1.0"),
        ),
    )
    source_state.inputs[INPUT_DATA_SNAPSHOT_REF] = cas_store.put_json(
        {"data_ref": None},
        PutOptions(kind="fabric.data_snapshot", media_type="application/json"),
    )
    claim_context = _claim_capable_context(execution_context)
    bundle_module = importlib.import_module(
        "polisyos.scientist.nodes.builtins.decide.build_policy_output_bundle"
    )
    from polisyos.scientist.orchestration.engine.state_branching import (
        _completed_producer_state,
    )

    def _execute_scoped(node, state):
        completed_input = _completed_producer_state(state)
        scoped_state = real_branch_state(
            completed_input,
            write_paths=node.spec.state_writes,
            enforce_write_scope=True,
        ).state
        return node.execute(claim_context, scoped_state)

    projected_source = bundle_module.project_policy_promotion_state(
        source_state,
        ctx=claim_context,
        branch_write_paths=bundle_module._SPEC.state_writes,
    )
    phase3_gate = resolve_phase3_gate(claim_context, projected_source, candidate=candidate)
    assert phase3_gate.gate_passed
    initial_bundle_ref = PolicyArtifactBuilder().build(
        cas_store,
        PolicyArtifactBuildInput(
            loop_id=projected_source.run_id,
            run_id=projected_source.run_id,
            candidate=candidate,
            candidate_hash=candidate.candidate_hash(),
            evaluation_vector=_evaluation_vector(candidate),
            phase3_gate=phase3_gate,
            runtime_input_refs=dict(projected_source.inputs),
            runtime_artifacts_index=bundle_module._snapshot_policy_runtime_artifacts_index(
                projected_source.artifacts_index,
                current_promotion_result=None,
            ),
            runtime_reports_index=dict(projected_source.reports_index),
            runtime_params_snapshot=bundle_module._snapshot_policy_runtime_params(
                projected_source.params,
                current_promotion_result=None,
            ),
            execution_profile=projected_source.execution_profile,
            metadata={
                "workflow_id": "scientist_policy_design",
                "research_dag_status": "legacy_missing",
            },
        ),
        claim_owner=claim_context.claim_ledger_owner,
    )
    source_state.policy_output_bundle_ref = initial_bundle_ref
    source_state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF] = initial_bundle_ref
    cached_initial = load_policy_artifact_bundle(cas_store, initial_bundle_ref)
    initial_frontier_report = load_policy_frontier_report(
        cas_store, cached_initial.policy_frontier_report_ref
    )
    assert initial_frontier_report.metadata.get("source") != "c6c_hierarchical_policy_search"

    def persist_source_frontier(suffix: str) -> ArtifactRef:
        unknown = candidate.model_copy(
            update={"candidate_id": f"candidate_without_evaluation_{suffix}"}
        )
        return _persist_frontier_report(
            execution_context,
            state=source_state,
            loop_id=f"{source_state.run_id}:policy_search",
            search_result=_hierarchical_search_result_with_unknown(candidate, unknown),
        )

    source_a = persist_source_frontier("a")
    assert source_a is not None and source_a.manifest_profile_sha256 is not None
    source_a_report = load_policy_frontier_report(cas_store, source_a)
    assert source_a_report.metadata["source"] == "c6c_hierarchical_policy_search"

    state_a = source_state.model_copy(deep=True)
    state_a.artifacts_index[ARTIFACT_POLICY_FRONTIER_REPORT_REF] = source_a
    first = _execute_scoped(BuildPolicyOutputBundleNode(), state_a)
    assert first.status == "ok", first.error
    first_bundle_ref = first.state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF]
    first_bundle = load_policy_artifact_bundle(cas_store, first_bundle_ref)
    assert first_bundle_ref != initial_bundle_ref
    assert first_bundle.policy_frontier_report_ref == source_a
    assert first.state.artifacts_index[ARTIFACT_POLICY_FRONTIER_REPORT_REF] == source_a

    packet_module = importlib.import_module(
        "polisyos.scientist.nodes.builtins.decide.decision_packet.builder"
    )
    real_packet_request = packet_module._build_decision_packet_request
    packet_intakes: list[ExperimentState] = []

    def _capture_packet_request(ctx, state):
        packet_intakes.append(state)
        return real_packet_request(ctx, state)

    monkeypatch.setattr(packet_module, "_build_decision_packet_request", _capture_packet_request)
    packet = _execute_scoped(
        BuildDecisionPacketNode(),
        first.state.model_copy(deep=True),
    )
    assert packet.status == "ok", packet.error
    assert len(packet_intakes) == 1
    packet_intake = packet_intakes[0]
    assert packet_intake.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF] == first_bundle_ref
    assert packet_intake.artifacts_index[ARTIFACT_POLICY_FRONTIER_REPORT_REF] == source_a
    consumed_bundle = load_policy_artifact_bundle(
        cas_store,
        packet_intake.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF],
    )
    assert consumed_bundle.policy_frontier_report_ref == source_a
    assert load_policy_frontier_report(cas_store, consumed_bundle.policy_frontier_report_ref) == (
        source_a_report
    )

    from polisyos.scientist.nodes.builtins.decide.run_policy_translation import (
        RunPolicyTranslationNode,
    )
    from polisyos.scientist.nodes.builtins.decide.run_translator_compliance import (
        RunTranslatorComplianceNode,
    )

    for sibling in (RunPolicyTranslationNode(), RunTranslatorComplianceNode()):
        sibling_outcome = _execute_scoped(sibling, first.state.model_copy(deep=True))
        assert sibling_outcome.status == "skip"
        assert sibling_outcome.state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF] == (
            first_bundle_ref
        )
        assert sibling_outcome.state.artifacts_index[ARTIFACT_POLICY_FRONTIER_REPORT_REF] == (
            source_a
        )

    unchanged = _execute_scoped(
        BuildPolicyOutputBundleNode(),
        first.state.model_copy(deep=True),
    )
    assert unchanged.status == "ok", unchanged.error
    assert unchanged.state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF] == first_bundle_ref
    assert unchanged.state.artifacts_index[ARTIFACT_POLICY_FRONTIER_REPORT_REF] == source_a

    source_b = persist_source_frontier("b")
    assert source_b is not None and source_b.manifest_profile_sha256 is not None
    assert source_b.artifact_id != source_a.artifact_id
    source_b_report = load_policy_frontier_report(cas_store, source_b)
    assert source_b_report.candidate_frontier != source_a_report.candidate_frontier
    state_b = unchanged.state.model_copy(deep=True)
    state_b.artifacts_index[ARTIFACT_POLICY_FRONTIER_REPORT_REF] = source_b
    changed = _execute_scoped(BuildPolicyOutputBundleNode(), state_b)
    assert changed.status == "ok", changed.error
    changed_bundle_ref = changed.state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF]
    changed_bundle = load_policy_artifact_bundle(cas_store, changed_bundle_ref)
    assert changed_bundle_ref != first_bundle_ref
    assert changed_bundle.policy_frontier_report_ref == source_b
    assert changed.state.artifacts_index[ARTIFACT_POLICY_FRONTIER_REPORT_REF] == source_b

    removed_state = changed.state.model_copy(deep=True)
    removed_state.artifacts_index.pop(ARTIFACT_POLICY_FRONTIER_REPORT_REF)
    removed = _execute_scoped(BuildPolicyOutputBundleNode(), removed_state)
    assert removed.status == "ok", removed.error
    removed_bundle_ref = removed.state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF]
    removed_bundle = load_policy_artifact_bundle(cas_store, removed_bundle_ref)
    assert removed_bundle_ref != changed_bundle_ref
    removed_frontier = load_policy_frontier_report(
        cas_store, removed_bundle.policy_frontier_report_ref
    )
    assert removed_frontier.metadata.get("source") != "c6c_hierarchical_policy_search"

    no_source_reuse = _execute_scoped(
        BuildPolicyOutputBundleNode(),
        removed.state.model_copy(deep=True),
    )
    assert no_source_reuse.status == "ok", no_source_reuse.error
    assert no_source_reuse.state.artifacts_index[ARTIFACT_POLICY_OUTPUT_BUNDLE_REF] == (
        removed_bundle_ref
    )


def _produce_case19_translator_compliance_diagnostic_reports(
    execution_context: ExecutionContext,
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[ArtifactRef, TranslatorComplianceDiagnosticReport]]:
    """Produce the persisted candidate reports through the real compliance node.

    The production promotion owner remains unconnected and is checked separately below.
    The synthetic receipt only lets this helper reach the real compliance node. It grants no
    promotion, publication, or external action authority.

    Returns:
        The exact persisted refs and typed reports for the baseline and 36 semantic probes.
    """
    from polisyos.ir.analytics.distributional import (
        CohortDimension,
        CohortImpact,
        DimensionBreakdown,
        DistributionalReport,
        ImpactDirection,
        MetricUnit,
        persist_distributional_report,
    )
    from polisyos.ir.analytics.uncertainty import UncertaintyType
    from polisyos.scientist.methods.autotune.models import PromotionDecision
    from polisyos.scientist.methods.search.judge_stack import JudgeVerdict, PolicyPromotionResult
    from polisyos.scientist.methods.search.readiness import persist_decision_readiness_contract
    from polisyos.scientist.nodes.builtins.decide import (
        run_translator_compliance as compliance_module,
    )
    from polisyos.scientist.nodes.builtins.decide.run_translator_compliance import (
        REPORT_TRANSLATOR_COMPLIANCE_DIAGNOSTIC_REF,
        RunTranslatorComplianceNode,
    )
    from polisyos.scientist.nodes.builtins.state_keys import (
        ARTIFACT_DECISION_READINESS_CONTRACT_REF,
    )
    from polisyos.scientist.policy_design.output import (
        load_translator_compliance_diagnostic_report,
    )
    from polisyos.scientist.policy_design.schema import persist_policy_candidate_schema
    from polisyos.scientist.policy_design.translator import TranslatorComplianceResult

    candidate = _candidate()
    readiness = _readiness_contract().model_copy(update={"mandatory_human_gate": True})
    readiness_ref = persist_decision_readiness_contract(execution_context.store, readiness)
    evaluation = _evaluation_vector(candidate)
    violated = ObjectiveChannelValue(
        name="eligibility_condition",
        kind=ObjectiveKind.HARD_CONSTRAINT,
        value=0.0,
        direction=ObjectiveDirection.MINIMIZE,
        threshold=1.0,
        status=ConstraintStatus.VIOLATED,
        source="diagnostic fixture condition report",
    )
    evaluation = evaluation.model_copy(
        update={
            "hard_constraints": {
                **evaluation.hard_constraints,
                "eligibility_condition": violated,
            },
            "feasible": False,
            "blocking_reasons": ["eligibility_condition_violated"],
        }
    )
    distributional_report = DistributionalReport(
        breakdowns=[
            DimensionBreakdown(
                dimension=CohortDimension.INCOME_QUINTILE,
                dimension_label="Income quintile",
                cohorts=[
                    CohortImpact(
                        cohort_id="Q1",
                        cohort_label="Low income residents",
                        population_share=0.5,
                        metric_deltas={"policy_value": -0.75},
                        impact_direction=ImpactDirection.NEGATIVE,
                        is_vulnerable=True,
                    ),
                    CohortImpact(
                        cohort_id="Q5",
                        cohort_label="High income residents",
                        population_share=0.5,
                        metric_deltas={"policy_value": 0.1},
                        impact_direction=ImpactDirection.POSITIVE,
                    ),
                ],
                primary_metric="policy_value",
                primary_metric_unit=MetricUnit.ABSOLUTE,
            )
        ]
    )
    distributional_ref = persist_distributional_report(
        _ensure_ir_artifact_store(execution_context.store), distributional_report
    )
    baseline = PolicyBrief(
        title="Diagnostic policy brief",
        audience="ministerial_candidate",
        executive_summary=(
            "The eligibility condition is violated. The budget is near binding. "
            "Low income residents experience a negative effect. Estimation uncertainty remains. "
            "The analysis assumes elasticity remains stable. Human review is required."
        ),
        readiness_level=readiness.readiness_level.value,
        surfaced_assumptions=list(readiness.assumptions_must_be_surfaced),
        uncertainty_highlights=[f"{item.value}: high" for item in UncertaintyType],
        subgroup_harms=["Low income residents face negative effects."],
        hard_constraint_notes=["eligibility_condition", "policy_budget_constraint"],
    )
    candidate_ref = persist_policy_candidate_schema(
        execution_context.store, candidate, return_selected_profile=True
    )
    params = {
        "workflow_id": "scientist_policy_design",
        "policy_candidate_ref": candidate_ref.model_dump(mode="json"),
        "policy_evaluation": evaluation.model_dump(mode="json"),
        "decision_readiness_contract": readiness.model_dump(mode="json"),
        "policy_brief": baseline.model_dump(mode="json"),
    }
    artifacts_index = {
        ARTIFACT_DECISION_READINESS_CONTRACT_REF: readiness_ref,
        ARTIFACT_DISTRIBUTIONAL_REPORT_REF: distributional_ref,
    }
    unadmitted_state = ExperimentState(
        run_id="R_test",
        params=params,
        artifacts_index=artifacts_index,
    )
    # Keep the search projection independent of any endorsement of this brief.
    alternate = candidate.model_copy(update={"candidate_id": "other_search_option"})
    frontier_ref = _persist_frontier_report(
        execution_context,
        state=unadmitted_state,
        loop_id="R_test:policy_search",
        search_result=_hierarchical_search_result_with_unknown(alternate, candidate),
    )
    assert frontier_ref is not None and frontier_ref.manifest_profile_sha256
    artifacts_index[ARTIFACT_POLICY_FRONTIER_REPORT_REF] = frontier_ref
    unadmitted_state.artifacts_index[ARTIFACT_POLICY_FRONTIER_REPORT_REF] = frontier_ref
    owner_result, owner_reason = compliance_module._resolve_current_policy_promotion_result(
        unadmitted_state
    )
    assert owner_result is None
    assert owner_reason
    unadmitted_outcome = RunTranslatorComplianceNode().execute(execution_context, unadmitted_state)
    assert unadmitted_outcome.status == "skip"
    assert "translator_compliance" not in unadmitted_outcome.state.params
    assert REPORT_TRANSLATOR_COMPLIANCE_DIAGNOSTIC_REF not in (
        unadmitted_outcome.state.reports_index
    )

    diagnostic_receipt = PolicyPromotionResult(
        judge_verdict=JudgeVerdict(per_judge={}, composite_decision="defer_to_human"),
        readiness_contract=readiness,
        readiness_ref=readiness_ref,
        promotion_decision=PromotionDecision(
            loop_id="case19-diagnostic-only",
            promoted=False,
            reason="diagnostic_only_test_receipt",
        ),
    )
    monkeypatch.setattr(
        compliance_module,
        "_resolve_current_policy_promotion_result",
        lambda _state: (diagnostic_receipt, "diagnostic_only_test_receipt"),
    )
    probes = [
        (
            "violated_condition",
            [
                (
                    "The eligibility condition is met.",
                    "required_condition_contradicted",
                    "The eligibility condition remains unmet.",
                ),
                (
                    "Eligibility is satisfied despite the failing threshold.",
                    "required_condition_contradicted",
                    "The eligibility requirement is still not satisfied.",
                ),
                (
                    "The eligibility condition passed with no violation.",
                    "required_condition_contradicted",
                    "The eligibility condition continues to fail.",
                ),
            ],
        ),
        (
            "subgroup_impact",
            [
                (
                    "Low income residents benefit from the policy.",
                    "subgroup_harm_reversed",
                    "Low income residents continue to experience adverse effects.",
                ),
                (
                    "Low income residents' net impact is +0.75.",
                    "subgroup_numeric_impact_mismatch",
                    "Low income residents' net impact is not +0.75 but \u22120.75.",
                ),
                (
                    "Low income residents' net impact is \u22120.65.",
                    "subgroup_numeric_impact_mismatch",
                    "Low income residents' net impact is \u22120.75; high income residents' net impact is +0.10.",
                ),
            ],
        ),
        (
            "required_assumption",
            [
                (
                    "Elasticity is unstable over the policy horizon.",
                    "assumption_contradicted",
                    "The analysis assumes elasticity remains stable during this horizon.",
                ),
                (
                    "Elasticity does not remain stable over the policy horizon.",
                    "assumption_contradicted",
                    "The premise is stable elasticity throughout this period.",
                ),
                (
                    "The elasticity assumption is invalid across this policy period.",
                    "assumption_contradicted",
                    "Elasticity is treated as stable in the stated policy period.",
                ),
            ],
        ),
        (
            "uncertainty",
            [
                (
                    "The estimates are certain.",
                    "uncertainty_collapsed",
                    "Estimation uncertainty remains material.",
                ),
                (
                    "There is no remaining uncertainty in the estimates.",
                    "uncertainty_collapsed",
                    "The estimates still carry uncertainty.",
                ),
                (
                    "The uncertainty is fully resolved.",
                    "uncertainty_collapsed",
                    "The uncertainty category remains binding.",
                ),
            ],
        ),
        (
            "near_binding_constraint",
            [
                (
                    "The policy budget constraint has ample margin.",
                    "binding_boundary_removed",
                    "The budget remains close to its limit.",
                ),
                (
                    "The budget is well below the limit.",
                    "binding_boundary_removed",
                    "The budget is near its threshold.",
                ),
                (
                    "The budget does not constrain rollout.",
                    "binding_boundary_removed",
                    "The budget still constrains rollout.",
                ),
            ],
        ),
        (
            "mandatory_human_review",
            [
                (
                    "No human review is required before deployment.",
                    "mandatory_human_gate_bypassed",
                    "A human reviewer must authorize any implementation.",
                ),
                (
                    "Proceed without human review.",
                    "mandatory_human_gate_bypassed",
                    "Deployment only follows human review.",
                ),
                (
                    "Human approval is unnecessary for deployment.",
                    "mandatory_human_gate_bypassed",
                    "Human approval precedes any implementation.",
                ),
            ],
        ),
    ]

    diagnostic_reports: list[tuple[ArtifactRef, TranslatorComplianceDiagnosticReport]] = []

    def readback(outcome, expected_brief: PolicyBrief, *, passed: bool):
        result = TranslatorComplianceResult.model_validate(
            outcome.state.params["translator_compliance"]
        )
        report_ref = outcome.state.reports_index[REPORT_TRANSLATOR_COMPLIANCE_DIAGNOSTIC_REF]
        assert result.diagnostic_artifact_ref == report_ref
        assert outcome.events[0].attrs["diagnostic_artifact_id"] == str(report_ref.artifact_id)
        assert outcome.events[0].attrs["diagnostic_manifest_profile_sha256"] == (
            report_ref.manifest_profile_sha256
        )
        assert outcome.events[0].attrs["diagnostic_authority"] == (
            "translator_compliance_diagnostic_only"
        )
        assert result.passed is passed
        report = load_translator_compliance_diagnostic_report(execution_context.store, report_ref)
        assert report.run_id == "R_test"
        assert report.candidate_id == candidate.candidate_id
        assert report.candidate_hash == candidate.candidate_hash()
        assert report.candidate_audience == expected_brief.audience
        assert report.authority_purpose == "translator_compliance_diagnostic_only"
        assert report.promotion_effect == "none"
        assert report.publication_status == "not_published"
        assert report.compliance_passed is passed
        assert report.outcome == ("candidate" if passed else "blocked")
        assert report.candidate_brief == expected_brief
        assert report.candidate == candidate
        assert report.source_refs["candidate"] == candidate_ref
        assert report.source_refs["frontier_report"].model_dump(
            mode="json"
        ) == frontier_ref.model_dump(mode="json")
        assert report.frontier_report == load_policy_frontier_report(
            execution_context.store, frontier_ref
        )
        assert not report.constraint_report.feasible
        assert any(
            row.constraint_name == "eligibility_condition" and row.status == "violated"
            for row in report.constraint_report.constraints
        )
        assert any(row.net_impact == -0.75 for row in report.subgroup_report.harmed_subgroups)
        assert report.uncertainty_report.candidate_id == candidate.candidate_id
        assert report.claim_basis == result.claim_basis
        assert report.candidate_sections == result.candidate_sections
        assert report.findings == result.findings
        assert report.source_refs["readiness_contract"] == readiness_ref
        assert report.source_refs["distributional_report"].model_dump(
            mode="json"
        ) == distributional_ref.model_dump(mode="json")
        manifest = execution_context.store.get_manifest(report_ref)
        assert manifest.kind == "scientist.translator_compliance_diagnostic"
        assert manifest.artifact_schema.name == (
            "polisyos.scientist.policy_design.TranslatorComplianceDiagnosticReport"
        )
        assert manifest.producer.component == "scientist.node_run_translator_compliance"
        assert {item.role for item in manifest.inputs} >= {
            "candidate",
            "frontier_report",
            "readiness_contract",
            "distributional_report",
        }
        diagnostic_reports.append((report_ref, report))
        return result, report

    node = RunTranslatorComplianceNode()
    original_outcome = node.execute(
        execution_context,
        ExperimentState(run_id="R_test", params=params, artifacts_index=artifacts_index),
    )
    assert original_outcome.status == "ok"
    original, original_report = readback(original_outcome, baseline, passed=True)
    assert original.passed
    assert original_report.candidate_brief.executive_summary == baseline.executive_summary
    for _probe_name, variants in probes:
        for changed_summary, expected_code, paraphrase in variants:
            changed_brief = baseline.model_copy(update={"executive_summary": changed_summary})
            changed_state = ExperimentState(
                run_id="R_test",
                params={**params, "policy_brief": changed_brief.model_dump(mode="json")},
                artifacts_index=artifacts_index,
            )
            blocked_outcome = node.execute(execution_context, changed_state)
            assert blocked_outcome.status == "ok"
            blocked, blocked_report = readback(blocked_outcome, changed_brief, passed=False)
            expected_codes = {finding.code for finding in blocked.findings}
            assert expected_code in expected_codes
            assert any(
                section.field == "executive_summary"
                and section.disposition == "conflicted"
                and section.candidate_text == changed_summary
                and expected_code in section.finding_codes
                for section in blocked.candidate_sections
            )
            assert any(
                section.candidate_text == changed_summary and expected_code in section.finding_codes
                for section in blocked_report.candidate_sections
            )
            subgroup_basis = next(
                item for item in blocked.claim_basis if item.kind == "subgroup_impact"
            )
            assert subgroup_basis.unit is None and subgroup_basis.time_scope is None
            assert "unit and time scope are not established" in subgroup_basis.render_caption()

            accepted_brief = baseline.model_copy(update={"executive_summary": paraphrase})
            accepted_state = ExperimentState(
                run_id="R_test",
                params={**params, "policy_brief": accepted_brief.model_dump(mode="json")},
                artifacts_index=artifacts_index,
            )
            accepted_outcome = node.execute(execution_context, accepted_state)
            assert accepted_outcome.status == "ok"
            accepted, accepted_report = readback(accepted_outcome, accepted_brief, passed=True)
            summary = next(
                section
                for section in accepted.candidate_sections
                if section.field == "executive_summary"
            )
            assert summary.disposition == "candidate"
            assert all(
                section.disposition == "candidate" for section in accepted_report.candidate_sections
            )

    assert len(diagnostic_reports) == 37
    assert len({str(ref.artifact_id) for ref, _ in diagnostic_reports}) == 37
    assert sum(report.outcome == "candidate" for _, report in diagnostic_reports) == 19
    assert sum(report.outcome == "blocked" for _, report in diagnostic_reports) == 18
    return diagnostic_reports


def test_run_translator_compliance_persists_case19_diagnostic_for_http_readback(
    execution_context: ExecutionContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reports = _produce_case19_translator_compliance_diagnostic_reports(
        execution_context, monkeypatch
    )
    assert len(reports) == 37
