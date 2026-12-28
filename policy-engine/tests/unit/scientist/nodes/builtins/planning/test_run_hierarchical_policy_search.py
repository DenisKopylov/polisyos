from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from polisyos.core.artifacts import CanonInfo, FileSystemCAS, PutOptions, SchemaInfo
from polisyos.core.artifacts.manifest import ArtifactTenantContextInfo
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.run.context import RunContext
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.ir.governance.policy_spec import (
    InterventionSpec,
    ParameterSpec,
    PolicySearchLevel,
    PolicySpec,
    TemporalInterventionSequence,
)
from polisyos.ir.governance.problem_frame import (
    ObjectiveSpec,
    ProblemDomain,
    ProblemFrame,
    ProblemFrameCapacity,
    problem_frame_capacity_scope,
)
from polisyos.ir.governance.schedule import ScheduleSpec
from polisyos.ir.governance.selector_expr import SelectorPredicate
from polisyos.ir.kernel.values import MoneyValue
from polisyos.ir.model_layer.model_spec import AssumptionSpec, AssumptionType, ModelSpec
from polisyos.ir.model_layer.types import OptimizationDirection, SelectorOperator
from polisyos.ir.observation.contracts import StrategicResponseChannel
from polisyos.ir.trinity import TrinityBundle
from polisyos.ir.trinity.loaders import TrinityLoadError, load_trinity_bundle_artifact
from polisyos.lex import (
    InterventionKnobSpec,
    LexInterventionCompiler,
    LexPolicyBundleInput,
    LexProvisionDirective,
)
from polisyos.scientist.methods.autotune.models import BayesianSourceProfile
from polisyos.scientist.methods.search.contracts import (
    ParetoBasisScope,
    ParetoViewAssessment,
    ParetoViewProjection,
)
from polisyos.scientist.methods.search.objective import (
    MethodMetricObservation,
    MethodMetricPredicateEvidence,
    ObjectiveScoreStatus,
    SelectedMethodMetricArtifactRef,
    _assess_default_search_objective,
)
from polisyos.scientist.methods.search.strategies.transfer import (
    RunFingerprint,
    TransferLearningManager,
)
from polisyos.scientist.methods.search.strategies.types import Evaluation
from polisyos.scientist.methods.search.transfer_context import (
    TransferScopeRefusedError,
    resolve_transfer_context,
)
from polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search import (
    ARTIFACT_POLICY_FRONTIER_REPORT_REF,
    HierarchicalPolicySearchAdapter,
    RunHierarchicalPolicySearchNode,
    _candidate_rank_key,
    _CandidateEvaluationRecord,
    _evaluate_candidate_payload,
    _iter_candidate_records,
    _journal_search_result,
    _persist_frontier_report,
    _persist_trinity_bundle,
    _resolve_search_candidate,
    _select_champion_candidate,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.protocol import NodeOutcome
from polisyos.scientist.orchestration.engine.retry import _node_facing_context
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.state_branching import (
    branch_state as real_branch_state,
)
from polisyos.scientist.policy_design.objectives import (
    ObjectiveStack,
    PolicyEvaluationBundle,
    PolicyEvaluationVector,
)
from polisyos.scientist.policy_design.output import (
    PolicyFrontierReport,
    load_policy_frontier_report,
)
from polisyos.scientist.policy_design.schema import (
    BudgetAllocationEntry,
    BudgetPeriodCapacity,
    FallbackVariant,
    PolicyCandidateSchema,
)
from polisyos.scientist.policy_design.search import (
    HierarchicalSearchCapacity,
    HierarchicalSearchConfig,
    HierarchicalSearchCoordinator,
    StructureCandidate,
)
from polisyos.scientist.policy_design.search import (
    PolicySearchLevel as ScientistPolicySearchLevel,
)


def test_hierarchical_policy_search_adapter_is_scientist_owned() -> None:
    assert HierarchicalPolicySearchAdapter.__module__ == (
        "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search"
    )


def test_node_adapter_propagates_selected_capacity_and_invalidates_cached_result(
    execution_context: ExecutionContext, minimal_state: ExperimentState
) -> None:
    capacity = HierarchicalSearchCapacity(
        profile_id="selected_local", version="2", max_structure_candidates=65
    )
    adapter = HierarchicalPolicySearchAdapter(search_capacity=capacity)
    requested = {"max_structure_candidates": 65}
    candidate = adapter.build_candidate(_bundle())
    with pytest.raises(ValueError, match="selected search capacity"):
        HierarchicalPolicySearchAdapter().instantiate_search_config(requested)
    with problem_frame_capacity_scope(ProblemFrameCapacity(profile_id="legacy", version="1.0")):
        result = adapter.run_search(candidate, loop_id="selected_node", search_config=requested)
        journal = _journal_search_result(result, search_capacity=capacity)
    assert journal["state"]["applied_search_config"]["max_structure_candidates"] == 65
    assert journal["state"]["selected_search_capacity"]["profile_id"] == "selected_local"

    state = minimal_state.model_copy(deep=True)
    state.params["hierarchical_policy_search_config"] = requested
    cached = state.model_copy(deep=True)
    cached.params["policy_search_result"] = journal
    outcome = NodeOutcome(status="ok", state=cached)
    node = RunHierarchicalPolicySearchNode(search_capacity=capacity)
    rebuilt = replace(node)
    assert rebuilt == node and rebuilt.search_capacity == capacity
    assert rebuilt._adapter._search_capacity == capacity
    assert node != RunHierarchicalPolicySearchNode()
    frame_profile = ProblemFrameCapacity(
        profile_id="selected_frame", version="1", max_objectives=21
    )
    framed_node = RunHierarchicalPolicySearchNode(problem_frame_capacity=frame_profile)
    assert replace(framed_node).problem_frame_capacity == frame_profile
    assert replace(framed_node)._adapter._problem_frame_capacity == frame_profile
    # Even internally consistent data is not evidence that the cached evaluation
    # belongs to this run until its selected inputs and result are independently bound.
    assert not node.validate_cache_hit(execution_context, state, outcome)
    assert not RunHierarchicalPolicySearchNode().validate_cache_hit(
        execution_context, state, outcome
    )
    cached.params["policy_search_result"]["state"]["applied_search_config"][
        "max_structure_candidates"
    ] = 64
    assert not node.validate_cache_hit(execution_context, state, outcome)
    cached.params["policy_search_result"]["state"]["applied_search_config"][
        "max_structure_candidates"
    ] = 65
    cached.params["policy_search_result"]["state"]["structure_candidates"][0]["candidate"][
        "implementation_notes"
    ] = ["replacement"]
    assert not node.validate_cache_hit(execution_context, state, outcome)

    fallback_bundle = candidate.trinity_bundle.model_copy(
        update={
            "model_spec": candidate.trinity_bundle.model_spec.model_copy(
                update={"model_id": "alternative_model"}
            )
        }
    )
    bounded_candidate = candidate.model_copy(
        update={
            "fallback_variants": [FallbackVariant(variant_id="alt", trinity_bundle=fallback_bundle)]
        }
    )
    with problem_frame_capacity_scope(ProblemFrameCapacity(profile_id="legacy", version="1.0")):
        bounded = adapter.run_search(
            bounded_candidate,
            loop_id="bounded_node",
            search_config={"max_structure_candidates": 1},
        )
        bounded_journal = _journal_search_result(bounded, search_capacity=capacity)
    assert bounded_journal["state"]["deferred_structure_candidates"]
    cached.params["policy_search_result"] = bounded_journal
    bounded_journal["state"]["deferred_structure_candidates"].clear()
    assert not node.validate_cache_hit(execution_context, state, outcome)


def test_search_candidate_route_refuses_same_trinity_bytes_with_wrong_schema(
    execution_context,
) -> None:
    store = execution_context.store
    bundle = _bundle()
    spec = CanonSpec(forbid_floats=False, exclude_none=False)
    trinity_ref = store.put_bytes(
        to_canonical_bytes(bundle, spec),
        PutOptions(
            kind=TrinityBundle.ARTIFACT_KIND,
            media_type=TrinityBundle.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name="polisyos.test.TrinityBundle", version="9.9"),
            canon=CanonInfo.from_spec(spec),
        ),
        return_selected_profile=True,
    )
    state = ExperimentState(
        run_id="R_search_wrong_trinity_owner",
        inputs={"trinity_bundle_ref": trinity_ref},
    )

    with pytest.raises(TrinityLoadError, match="manifest does not match"):
        _resolve_search_candidate(execution_context, state)


@pytest.mark.parametrize("source", ["policy_candidate_schema", "lex_policy_bundle_input"])
def test_search_refuses_another_program_before_trial_or_checkpoint(
    execution_context, minimal_state, source: str
) -> None:
    from polisyos.core.artifacts import ensure_ir_artifact_store
    from polisyos.ir.trinity.loaders import persist_trinity_bundle_artifact

    selected = _bundle()
    ref = persist_trinity_bundle_artifact(
        ensure_ir_artifact_store(execution_context.store), selected
    )
    minimal_state.inputs["trinity_bundle_ref"] = ref
    other = selected.model_copy(
        update={"policy_spec": selected.policy_spec.model_copy(update={"policy_id": "other"})}
    )
    minimal_state.params[source] = (
        PolicyCandidateSchema.from_trinity_bundle(other)
        if source == "policy_candidate_schema"
        else LexPolicyBundleInput(trinity_bundle=other)
    )
    with patch.object(HierarchicalPolicySearchAdapter, "run_search") as search:
        outcome = RunHierarchicalPolicySearchNode().execute(execution_context, minimal_state)
    search.assert_not_called()
    assert outcome.status == "fail" and outcome.error is not None
    assert "policy_search_trinity_input_mismatch" in outcome.error.message
    assert outcome.state.inputs["trinity_bundle_ref"] == ref
    assert "policy_search_result" not in outcome.state.params


def _selector() -> SelectorPredicate:
    return SelectorPredicate(
        field="region_code",
        operator=SelectorOperator.EQUALS,
        value="UA-30",
    )


def _bundle() -> TrinityBundle:
    return TrinityBundle(
        problem_frame=ProblemFrame(
            problem_id="ua_policy_problem",
            domain=ProblemDomain.FISCAL,
            objectives=[
                ObjectiveSpec(
                    objective_id="employment_goal",
                    metric_id="employment_rate",
                    direction=OptimizationDirection.MAXIMIZE,
                )
            ],
        ),
        policy_spec=PolicySpec(
            policy_id="ua_policy",
            interventions=[
                InterventionSpec(
                    intervention_id="wage_support",
                    kind="wage_subsidy",
                    target=_selector(),
                    schedule=ScheduleSpec(start_step=0, duration_steps=3),
                    params={"amount": MoneyValue(amount=Decimal("1000"), currency="UAH")},
                )
            ],
            parameters=[
                ParameterSpec(
                    param_id="wage_support_amount",
                    intervention_id="wage_support",
                    param_path="amount",
                    default_value=MoneyValue(amount=Decimal("1000"), currency="UAH"),
                    min_value=MoneyValue(amount=Decimal("500"), currency="UAH"),
                    max_value=MoneyValue(amount=Decimal("2000"), currency="UAH"),
                )
            ],
        ),
        model_spec=ModelSpec(
            model_id="ua_model",
            data_snapshot_ref="sha256:" + "2" * 64,
            assumptions=[
                AssumptionSpec(
                    assumption_id="stable_labor_demand",
                    assumption_type=AssumptionType.PARAMETRIC,
                    description="Labor-demand response remains stable within the rollout horizon.",
                )
            ],
        ),
    )


def _candidate_with_objective(
    candidate_id: str,
    *,
    objective_id: str,
    metric_id: str,
    direction: OptimizationDirection,
    target: Decimal | None = None,
) -> PolicyCandidateSchema:
    bundle = _bundle()
    problem_frame = bundle.problem_frame.model_copy(
        update={
            "objectives": [
                ObjectiveSpec(
                    objective_id=objective_id,
                    metric_id=metric_id,
                    direction=direction,
                    target=target,
                )
            ]
        }
    )
    return PolicyCandidateSchema.from_trinity_bundle(
        bundle.model_copy(update={"problem_frame": problem_frame}),
        candidate_id=candidate_id,
    )


def _method_metric_observation(
    objective: ObjectiveSpec,
    *,
    value: float,
    token: int,
) -> MethodMetricObservation:
    ref_kinds = {
        "binding_set_ref": "foundry.method_metric_binding_set",
        "execution_bundle_ref": "foundry.method_execution_bundle",
        "simulation_result_ref": "foundry.simulation_result",
        "environment_manifest_ref": "foundry.environment_manifest",
        "output_ref": "foundry.method_output",
        "input_capture_ref": "foundry.method_metric_input_capture",
    }
    refs = {
        field_name: SelectedMethodMetricArtifactRef(
            artifact_id=f"sha256:{token + index:064x}",
            kind=kind,
            media_type="application/json",
            manifest_profile_sha256=f"sha256:{token + index + 10:064x}",
        )
        for index, (field_name, kind) in enumerate(ref_kinds.items())
    }
    objective_payload = objective.model_dump(mode="json")
    target = objective_payload.get("target")
    target_sha256 = (
        None
        if target is None
        else hashlib.sha256(to_canonical_bytes({"target": target})).hexdigest()
    )
    return MethodMetricObservation(
        source_status="observed",
        **refs,
        binding_id=f"binding_{objective.objective_id}",
        objective_id=objective.objective_id,
        metric_id=objective.metric_id,
        metric_unit_id="USD" if objective.metric_id == "policy_cost" else "people",
        objective_direction=objective.direction.value,
        objective_weight=str(objective.weight),
        objective_target_present=target is not None,
        objective_target_sha256=target_sha256,
        objective_spec_sha256=hashlib.sha256(to_canonical_bytes(objective_payload)).hexdigest(),
        configured_objective_count=1,
        occurrence_id=f"invocation-{token}:0:metric-node",
        invocation_id=f"invocation-{token}",
        plan_index=0,
        node_id="metric-node",
        method_fqn="tests.policy_metric",
        method_version="1.0.0",
        method_abi_digest="a" * 64,
        method_abi_digest_algorithm="blake2b",
        slot_id=f"slot_{objective.metric_id}",
        population_id="population_all",
        axes=("population",),
        denominator_id="eligible_population",
        time_role="policy_outcome",
        quantity_kind="count",
        quantity_role="outcome",
        source_unit={
            "dimension": "currency" if objective.metric_id == "policy_cost" else "population",
            "symbol": "USD" if objective.metric_id == "policy_cost" else "people",
            "scale": 1.0,
        },
        target_unit=(
            {"kind": "money", "currency": "USD", "nominal_year": 2026}
            if objective.metric_id == "policy_cost"
            else {"kind": "count", "label": "people"}
        ),
        value=value,
        law_id="count_identity",
        law_version="1.0.0",
        law_code_digest="1" * 64,
        adapter_id="count_identity_adapter",
        adapter_version="1.0.0",
        adapter_code_digest="2" * 64,
        verifier_id="test_metric_verifier",
        verifier_revision="1.0.0",
        verifier_code_digest="3" * 64,
        checked_context_sha256="4" * 64,
        predicate_evidence=(
            MethodMetricPredicateEvidence(
                predicate_id="exact_metric_output_recomputed",
                classification="recomputed",
                evidence_ref=refs["input_capture_ref"],
            ),
        ),
    )


def _rank_record(
    candidate: PolicyCandidateSchema,
    *,
    value: float,
    token: int,
) -> _CandidateEvaluationRecord:
    objective = candidate.trinity_bundle.problem_frame.objectives[0]
    evaluation = PolicyEvaluationVector(
        candidate_id=candidate.candidate_id,
        method_metric_observations=(
            _method_metric_observation(objective, value=value, token=token),
        ),
    )
    return _CandidateEvaluationRecord(
        structure_id=candidate.candidate_id,
        candidate=candidate,
        evaluation=evaluation,
        feasible=True,
        objective_value=None,
        metadata={},
    )


def test_hierarchical_search_handoff_preserves_shared_enum_and_none_compatibility() -> None:
    bundle_input = LexPolicyBundleInput.model_validate(
        {
            "trinity_bundle": _bundle().model_dump(mode="python"),
            "compiled_interventions": None,
        }
    )
    plan = HierarchicalPolicySearchAdapter().build_request(bundle_input)

    assert bundle_input.compiled_interventions == []
    assert ScientistPolicySearchLevel is PolicySearchLevel
    assert plan.level_order == [
        PolicySearchLevel.STRUCTURE,
        PolicySearchLevel.PARAMETER,
        PolicySearchLevel.NARRATIVE,
    ]
    assert [level.value for level in plan.level_order] == [
        "structure",
        "parameter",
        "narrative",
    ]


def test_hierarchical_policy_search_adapter_validates_against_policy_design_api() -> None:
    adapter = HierarchicalPolicySearchAdapter()
    compiled = LexInterventionCompiler().compile(
        LexProvisionDirective(
            provision_ref="ua.public_wage.art7",
            intervention_id="wage_support",
            intervention_kind="wage_subsidy",
            target=_selector(),
            schedule=ScheduleSpec(start_step=0, duration_steps=3),
            params={"amount": MoneyValue(amount=Decimal("1000"), currency="UAH")},
            knobs=[
                InterventionKnobSpec(
                    param_id="wage_support_amount",
                    param_path="params.amount",
                    default_value=MoneyValue(amount=Decimal("1000"), currency="UAH"),
                )
            ],
            strategic_response_expected=True,
            transmission_channels=[StrategicResponseChannel.LABOR_CHANNEL],
        )
    )
    sequence = TemporalInterventionSequence(
        sequence_id="ua_wage_support_sequence",
        dynamic_intervention_id="dynamic_wage_support",
        steps=[
            {
                "step_id": "step_1",
                "effective_date": "2022-01",
                "intervention_id": "wage_support",
            }
        ],
    )
    bundle_input = LexPolicyBundleInput(
        trinity_bundle=_bundle(),
        compiled_interventions=[compiled],
        temporal_sequences=[sequence],
        metadata={"source_bundle": "ukraine_wave1", "jurisdiction": "UA", "country": "ua"},
    )
    candidate = adapter.build_candidate(bundle_input, policy_family="ua_wave1_policy")
    plan = adapter.build_request(
        bundle_input,
        search_config={
            "max_structure_candidates": 3,
            "max_parameter_iterations": 4,
            "narrative_top_k": 2,
        },
        policy_family="ua_wave1_policy",
        metadata={"country": "ua"},
    )
    coordinator = adapter.validate_policy_design_api(
        bundle_input,
        search_config={
            "max_structure_candidates": 3,
            "max_parameter_iterations": 4,
            "narrative_top_k": 2,
        },
        policy_family="ua_wave1_policy",
    )

    assert plan.level_order == ["structure", "parameter", "narrative"]
    assert coordinator._config.max_parameter_iterations == 4
    assert candidate.metadata["jurisdiction"] == "UA"
    assert candidate.metadata["country"] == "ua"
    assert candidate.metadata["domain"] == "fiscal"
    assert candidate.metadata["dynamic_intervention_ids"] == ["dynamic_wage_support"]
    assert candidate.metadata["strategic_intervention_kinds"] == ["wage_subsidy"]


def test_search_adapter_preserves_declared_geography_and_refuses_conflicts(
    execution_context: ExecutionContext, minimal_state: ExperimentState
) -> None:
    adapter = HierarchicalPolicySearchAdapter()
    supplied = LexPolicyBundleInput(
        trinity_bundle=_bundle(),
        metadata={"jurisdiction": "NL", "country": "nl", "jurisdiction_origin": "request"},
    )
    candidate = adapter.build_candidate(supplied)
    assert candidate.metadata["jurisdiction"] == "NL"
    assert candidate.metadata["country"] == "nl"
    assert candidate.metadata["jurisdiction_origin"] == "request"
    runtime = adapter.build_runtime_context(candidate, loop_id="netherlands")
    assert runtime["geography_metadata"]["jurisdiction"] == "NL"
    assert runtime["geography_metadata"]["jurisdiction_status"] == "consumer_asserted"
    assert runtime["geography_metadata"]["provenance"]["sources"]["jurisdiction"] == [
        "lex_input_metadata"
    ]
    still_known = adapter.build_runtime_context(
        candidate, loop_id="known", metadata={"country": None}
    )
    assert still_known["geography_metadata"]["country"] == "nl"
    with pytest.raises(ValueError, match="conflicting policy search jurisdiction"):
        adapter.build_candidate(supplied, metadata={"jurisdiction": "UA"})
    with pytest.raises(ValueError, match="conflicting policy search country"):
        adapter.build_runtime_context(candidate, loop_id="conflict", metadata={"country": "ua"})
    with pytest.raises(ValueError, match="geography projection is owned"):
        adapter.build_candidate(
            _bundle(),
            metadata={"jurisdiction": "NL", "jurisdiction_status": "institutionally_supplied"},
        )
    state = minimal_state.model_copy(deep=True)
    state.params["policy_candidate_schema"] = candidate
    state.params["lex_policy_bundle_input"] = supplied.model_copy(
        update={"metadata": {"jurisdiction": "UA"}}
    )
    with pytest.raises(ValueError, match="conflicting policy search jurisdiction"):
        _resolve_search_candidate(execution_context, state)

    unknown = adapter.build_candidate(_bundle())
    assert "jurisdiction" not in unknown.metadata and "country" not in unknown.metadata
    runtime = adapter.build_runtime_context(unknown, loop_id="unknown")
    assert runtime["geography_metadata"]["jurisdiction"] is None
    assert runtime["geography_metadata"]["jurisdiction_status"] == "not_established"
    assert runtime["geography_metadata"]["country_status"] == "not_established"
    unresolved = adapter.build_candidate(_bundle(), metadata={"jurisdiction": "not_established"})
    assert "jurisdiction" not in unresolved.metadata


def test_search_adapter_context_cannot_replace_geography_before_evaluator() -> None:
    bundle = _bundle()
    bundle = bundle.model_copy(
        update={"policy_spec": bundle.policy_spec.model_copy(update={"parameters": []})}
    )
    adapter = HierarchicalPolicySearchAdapter()
    observed: list[dict[str, Any]] = []

    def evaluate(_payload: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        observed.append(context["geography_metadata"])
        return {"simulation_results": {}}

    adapter.run_search(
        bundle,
        loop_id="unknown_geography",
        search_config={"enable_hybrid_seeds": False},
        initial_context={"request_id": "caller_run"},
        stage_b_evaluator=evaluate,
    )
    assert observed and observed[0]["jurisdiction_status"] == "not_established"
    for override in (
        {
            "geography_metadata": {
                "jurisdiction": "UA",
                "jurisdiction_status": "institutionally_supplied",
            }
        },
        {"country": "ua"},
        {"policy_search_plan": {"metadata": {"jurisdiction": "UA"}}},
    ):
        with pytest.raises(ValueError, match="cannot override the selected scope"):
            adapter.run_search(
                bundle,
                loop_id="forged_geography",
                search_config={"enable_hybrid_seeds": False},
                initial_context=override,
                stage_b_evaluator=evaluate,
            )
    assert len(observed) == 1


def test_hierarchical_policy_search_adapter_supports_candidate_without_tunable_parameters() -> None:
    adapter = HierarchicalPolicySearchAdapter()
    bundle = _bundle().model_copy(
        update={"policy_spec": _bundle().policy_spec.model_copy(update={"parameters": []})}
    )
    coordinator = adapter.validate_policy_design_api(bundle)
    observed: dict[str, str] = {}

    def evaluate(candidate_payload: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        nested = context["policy_search_context"]
        assert context["candidate_id"] == candidate_payload["candidate_id"]
        assert (
            nested["candidate_hash"]
            == context["candidate_hash"]
            == candidate_payload["candidate_hash"]
        )
        assert nested["structure_candidate_hash"] == candidate_payload["candidate_hash"]
        observed[nested["structure_id"]] = candidate_payload["candidate_hash"]
        return {
            "feasible": True,
            "objective_value": 0.0,
            "simulation_results": {"gdp_change": 0.1},
        }

    result = adapter.run_search(
        bundle,
        loop_id="loop_no_params",
        initial_context={"candidate_id": "old", "candidate_hash": "previous"},
        stage_b_evaluator=evaluate,
    )
    assert observed == {
        item.structure_id: item.candidate_hash
        for item in result.state.structure_candidates
        if item.accepted
    }
    assert result.state.pending_parameter_structure_ids == []

    assert coordinator is not None
    assert result.state.parameter_search_results
    payload = json.loads(json.dumps(_journal_search_result(result), allow_nan=False))
    assert all(
        record["best_objective"] is None
        for record in payload["state"]["parameter_search_results"].values()
    )
    first = next(iter(result.state.parameter_search_results.values()))
    assert first.best_objective == math.inf
    first.best_candidate = {"candidate": "invalid"}
    with pytest.raises(ValueError, match="non_finite_search_objective"):
        _journal_search_result(result)
    first.best_candidate = None
    result.state.parameter_search_results["absent_structure"] = first
    with pytest.raises(ValueError, match="structure_candidate_result_unbound"):
        _journal_search_result(result)
    with pytest.raises(ValueError, match="structure_candidate_result_unbound"):
        _iter_candidate_records(result)
    del result.state.parameter_search_results["absent_structure"]
    assert all(
        search_result.telemetry["parameterless_candidate"] is True
        for search_result in result.state.parameter_search_results.values()
    )
    assert all(
        search_result.best_candidate is None
        for search_result in result.state.parameter_search_results.values()
    )
    assert all(
        iteration.score_status is ObjectiveScoreStatus.NOT_ESTABLISHED
        and iteration.objective_value is None
        for search_result in result.state.parameter_search_results.values()
        for iteration in search_result.history
    )


def test_parameterless_search_retains_missing_and_deferred_narratives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = _bundle()
    bundle = bundle.model_copy(
        update={"policy_spec": bundle.policy_spec.model_copy(update={"parameters": []})}
    )
    candidate = HierarchicalPolicySearchAdapter().build_candidate(bundle)
    fallbacks = []
    for index in (1, 2):
        variant = bundle.model_copy(
            update={
                "model_spec": bundle.model_spec.model_copy(update={"model_id": f"model_{index}"})
            }
        )
        fallbacks.append(FallbackVariant(variant_id=f"fallback_{index}", trinity_bundle=variant))
    candidate = candidate.model_copy(update={"fallback_variants": fallbacks})
    supplied: list[str] = []
    requested: list[str] = []

    def build(structure: StructureCandidate, result: Any) -> object | None:
        assert result is not None
        supplied.append(structure.candidate_hash)
        return None if len(supplied) == 1 else object()

    def run_narratives(self: Any, bundles: list[tuple[str, object]]) -> list[Any]:
        requested.extend(
            candidate_hash for candidate_hash, _ in bundles[: self._config.narrative_top_k]
        )
        return []

    monkeypatch.setattr(HierarchicalSearchCoordinator, "run_narrative_search", run_narratives)
    result = HierarchicalPolicySearchAdapter().run_search(
        candidate,
        loop_id="parameterless_narratives",
        search_config={
            "max_structure_candidates": 3,
            "narrative_top_k": 1,
            "enable_hybrid_seeds": False,
        },
        stage_b_evaluator=lambda *_: {"simulation_results": {}},
        narrative_input_builder=build,
    )
    assert len(supplied) == 3
    assert requested == [supplied[1]]
    assert result.state.pending_parameter_structure_ids == []
    assert result.state.pending_narrative_candidate_hashes == [supplied[0], supplied[2]]
    assert result.state.narrative_scope == "limited"


def test_parameterless_direct_adapter_retains_selected_frame_for_evaluator() -> None:
    profile = ProblemFrameCapacity(profile_id="expanded_frame", version="1", max_objectives=21)
    bundle = _bundle()
    original = bundle.problem_frame.model_dump(mode="python")
    objective = original["objectives"][0]
    original["objectives"] = [objective] + [
        {**objective, "objective_id": f"extra_{index}"} for index in range(20)
    ]
    original.update(schema_version="1.1", capacity_profile=profile.model_dump(mode="python"))
    frame = ProblemFrame.model_validate(original, context={"problem_frame_capacity": profile})
    bundle = bundle.model_copy(
        update={
            "problem_frame": frame,
            "policy_spec": bundle.policy_spec.model_copy(update={"parameters": []}),
        }
    )
    adapter = HierarchicalPolicySearchAdapter(problem_frame_capacity=profile)
    candidate = adapter.build_candidate(bundle)
    assert adapter.build_request_from_trinity(bundle).candidate_id == candidate.candidate_id
    seen: list[dict[str, Any]] = []

    def evaluate(payload: dict[str, Any], _context: dict[str, Any]) -> dict[str, Any]:
        schema = {key: value for key, value in payload.items() if key != "candidate_hash"}
        assert (
            len(
                PolicyCandidateSchema.model_validate(schema).trinity_bundle.problem_frame.objectives
            )
            == 21
        )
        seen.append(schema)
        return {"simulation_results": {}}

    result = adapter.run_search(
        candidate,
        loop_id="expanded_parameterless",
        search_config={"enable_hybrid_seeds": False},
        stage_b_evaluator=evaluate,
    )
    assert result.state.parameter_search_results and seen
    with pytest.raises(ValueError, match="capacity"):
        PolicyCandidateSchema.model_validate(seen[0])


def test_search_consumers_refuse_swapped_results_even_if_labels_are_rewritten() -> None:
    adapter = HierarchicalPolicySearchAdapter()
    bundle = _bundle().model_copy(
        update={"policy_spec": _bundle().policy_spec.model_copy(update={"parameters": []})}
    )
    base = adapter.build_candidate(bundle)
    results = [
        adapter.run_search(
            base.model_copy(update={"candidate_id": name}),
            loop_id="shared_loop",
            search_config={"max_structure_candidates": 1, "enable_hybrid_seeds": False},
            stage_b_evaluator=lambda *_: {"simulation_results": {"gdp_change": 0.1}},
        )
        for name in ("candidate_left", "candidate_right")
    ]
    left, right = results
    state = left.state
    state.structure_candidates.extend(right.state.structure_candidates)
    state.parameter_search_results.update(right.state.parameter_search_results)
    assert _journal_search_result(left)
    assert _iter_candidate_records(left)
    first, second = state.structure_candidates
    outputs = state.parameter_search_results
    a, b = first.structure_id, second.structure_id
    outputs[a], outputs[b] = outputs[b], outputs[a]
    for consume in (_journal_search_result, _iter_candidate_records):
        with pytest.raises(ValueError, match="structure_candidate_result_mismatch"):
            consume(left)
    outputs[a].telemetry, outputs[b].telemetry = outputs[b].telemetry, outputs[a].telemetry
    outputs[a].search_id, outputs[b].search_id = outputs[b].search_id, outputs[a].search_id
    for consume in (_journal_search_result, _iter_candidate_records):
        with pytest.raises(ValueError, match="structure_candidate_result_mismatch"):
            consume(left)


@pytest.mark.parametrize("consume", [_journal_search_result, _iter_candidate_records])
def test_search_consumers_refuse_nested_mutation_after_coordinator_return(consume) -> None:
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(enable_hybrid_seeds=False)
    )
    candidate = HierarchicalPolicySearchAdapter().build_candidate(_bundle())
    result = coordinator.run(candidate, loop_id="readback")
    assert consume(result)
    result.state.structure_candidates[0].candidate.metadata["changed"] = True
    with pytest.raises(ValueError, match="structure_candidate_content_hash_mismatch"):
        consume(result)


def test_run_hierarchical_policy_search_adapter_assertion_is_not_swallowed(
    execution_context,
    minimal_state,
) -> None:
    candidate = MagicMock()

    try:
        with (
            patch(
                "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search._resolve_search_candidate",
                return_value=candidate,
            ),
            patch(
                "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search.HierarchicalPolicySearchAdapter.run_search",
                side_effect=AssertionError("search invariant"),
            ),
        ):
            with pytest.raises(AssertionError, match="search invariant"):
                RunHierarchicalPolicySearchNode().execute(execution_context, minimal_state)
    finally:
        execution_context.run.finalize(status="failed")


def test_run_hierarchical_policy_search_uses_branch_state_for_final_outputs(
    execution_context,
    minimal_state,
    artifact_ref_factory,
) -> None:
    candidate = PolicyCandidateSchema.from_trinity_bundle(_bundle(), candidate_id="champion")
    search_result = SimpleNamespace(model_dump=lambda mode="json": {"status": "ok"})
    calls: list[tuple[str, ...]] = []

    def _recording_branch_state(base_state, *, write_paths=()):
        calls.append(tuple(write_paths))
        return real_branch_state(base_state, write_paths=write_paths)

    with (
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search._resolve_search_candidate",
            return_value=candidate,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search.HierarchicalPolicySearchAdapter.run_search",
            return_value=search_result,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search._select_champion_candidate",
            return_value=candidate,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search._persist_trinity_bundle",
            return_value=artifact_ref_factory(kind="ir.trinity_bundle"),
        ),
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search._persist_frontier_report",
            return_value=artifact_ref_factory(kind="ir.policy_frontier_report"),
        ),
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search.branch_state",
            side_effect=_recording_branch_state,
        ),
    ):
        outcome = RunHierarchicalPolicySearchNode().execute(execution_context, minimal_state)

    assert outcome.status == "ok"
    assert any("params.policy_candidate_schema" in write_paths for write_paths in calls)


def test_no_registry_hierarchy_persists_candidates_without_global_frontier_claim(
    execution_context,
    minimal_state,
    artifact_ref_factory,
) -> None:
    candidate = PolicyCandidateSchema.from_trinity_bundle(
        _bundle(), candidate_id="candidate_without_registry"
    )
    candidate_hash = candidate.candidate_hash()
    rejected_candidate = candidate.model_copy(
        update={"candidate_id": "candidate_rejected_without_registry"}
    )
    rejected_candidate_hash = rejected_candidate.candidate_hash()
    search_result = SimpleNamespace(
        state=SimpleNamespace(
            structure_candidates=[
                SimpleNamespace(
                    structure_id="structure_without_registry",
                    candidate=candidate,
                    accepted=True,
                    candidate_hash=candidate_hash,
                    metadata={},
                ),
                SimpleNamespace(
                    structure_id="rejected_structure_without_registry",
                    candidate=rejected_candidate,
                    accepted=False,
                    candidate_hash=rejected_candidate_hash,
                    metadata={},
                ),
            ],
            parameter_search_results={},
        ),
        model_dump=lambda mode="json": {"status": "candidate_only"},
    )
    from polisyos.core.artifacts import ensure_ir_artifact_store
    from polisyos.ir.trinity.loaders import persist_trinity_bundle_artifact

    original = persist_trinity_bundle_artifact(
        ensure_ir_artifact_store(execution_context.store), candidate.trinity_bundle
    )
    minimal_state.inputs["trinity_bundle_ref"] = original
    minimal_state.params["policy_candidate_schema"] = candidate

    with (
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search.HierarchicalPolicySearchAdapter.run_search",
            return_value=search_result,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search._persist_trinity_bundle",
            return_value=artifact_ref_factory(kind="ir.trinity_bundle"),
        ),
    ):
        outcome = RunHierarchicalPolicySearchNode().execute(execution_context, minimal_state)

    assert outcome.status == "ok", outcome.error
    assert outcome.state.params["policy_search_result"]["champion_status"] == "not_established"
    assert outcome.state.inputs["trinity_bundle_ref"] == original
    assert "execution_refusal" not in outcome.state.params["policy_search_result"]
    report_ref = outcome.state.artifacts_index[ARTIFACT_POLICY_FRONTIER_REPORT_REF]
    fresh_store = FileSystemCAS(execution_context.store.root)
    assert fresh_store is not execution_context.store
    report = load_policy_frontier_report(fresh_store, report_ref)
    assert report.global_frontier == []
    assert [item.candidate_hash for item in report.candidate_frontier] == [candidate_hash]
    assert rejected_candidate_hash not in {
        item.candidate_hash for item in report.candidate_frontier
    }
    assert rejected_candidate_hash not in report.eligibility_unknown_candidate_hashes
    projection = report.view_projections["global_feasible"]
    assert projection.assessment.status == "denominator_limited"
    assert projection.assessment.basis_scope.scope == "not_established"
    assert projection.eligible_candidate_hashes == ()
    assert projection.assessment.input_count == 0
    assert projection.candidate_frontier_hashes == ()
    assert projection.unassessed_candidate_hashes == ()
    assert report.eligibility_unknown_candidate_hashes == (candidate_hash,)

    payload = report.model_dump(mode="json")
    payload["eligibility_unknown_candidate_hashes"] = []
    with pytest.raises(ValueError, match="Pareto denominator reconciliation status"):
        PolicyFrontierReport.model_validate(payload)


def test_hierarchical_report_limits_complete_rank_when_candidate_eligibility_is_unknown(
    execution_context,
    minimal_state,
) -> None:
    known = PolicyCandidateSchema.from_trinity_bundle(_bundle(), candidate_id="evaluated_candidate")
    unknown = PolicyCandidateSchema.from_trinity_bundle(
        _bundle(), candidate_id="unevaluated_candidate"
    )
    known_hash = known.candidate_hash()
    unknown_hash = unknown.candidate_hash()
    complete = ParetoViewProjection(
        view="global_feasible",
        assessment=ParetoViewAssessment(
            status="complete",
            coverage_status="complete",
            basis_scope=ParetoBasisScope(
                scope="declared",
                coordinate_ids=["policy_value"],
                basis_ref="test:hierarchical-objective-basis",
            ),
            input_count=1,
            assessed_count=1,
        ),
        eligible_candidate_hashes=(known_hash,),
        candidate_frontier_hashes=(known_hash,),
        ranked_frontier_hashes=(known_hash,),
    )
    known_record = SimpleNamespace(
        structure_id="known",
        candidate=known,
        evaluation=SimpleNamespace(feasible=True, primary={}, constraint_statuses={}),
        metadata={},
    )
    unknown_record = SimpleNamespace(
        structure_id="unknown",
        candidate=unknown,
        evaluation=None,
        metadata={},
    )
    search_result = SimpleNamespace(pareto_projection=complete)

    with patch(
        "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search"
        "._iter_candidate_records",
        return_value=[known_record, unknown_record],
    ):
        limited_ref = _persist_frontier_report(
            execution_context,
            state=minimal_state,
            loop_id="unknown-eligibility",
            search_result=search_result,
        )
    limited = load_policy_frontier_report(execution_context.store, limited_ref)
    assert limited.global_frontier == []
    assert {item.candidate_hash for item in limited.candidate_frontier} == {
        known_hash,
        unknown_hash,
    }
    assert limited.eligibility_unknown_candidate_hashes == (unknown_hash,)
    limited_projection = limited.view_projections["global_feasible"]
    assert limited_projection.assessment.status == "denominator_limited"
    assert limited.source_feasible_candidate_hashes == (known_hash,)
    assert limited_projection.eligible_candidate_hashes == (known_hash,)
    assert limited_projection.unassessed_candidate_hashes == (known_hash,)
    assert limited_projection.ranked_frontier_hashes == ()

    with patch(
        "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search"
        "._iter_candidate_records",
        return_value=[known_record],
    ):
        complete_ref = _persist_frontier_report(
            execution_context,
            state=minimal_state,
            loop_id="known-eligibility",
            search_result=search_result,
        )
    complete_report = load_policy_frontier_report(execution_context.store, complete_ref)
    assert [item.candidate_hash for item in complete_report.global_frontier] == [known_hash]
    assert complete_report.eligibility_unknown_candidate_hashes == ()
    assert complete_report.view_projections["global_feasible"].assessment.status == "complete"

    omitted_feasible_record = SimpleNamespace(
        structure_id="omitted-feasible",
        candidate=unknown,
        evaluation=SimpleNamespace(feasible=True, primary={}, constraint_statuses={}),
        metadata={},
    )
    with patch(
        "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search"
        "._iter_candidate_records",
        return_value=[known_record, omitted_feasible_record],
    ):
        omitted_ref = _persist_frontier_report(
            execution_context,
            state=minimal_state,
            loop_id="projection-omits-feasible-source",
            search_result=search_result,
        )
    omitted = load_policy_frontier_report(execution_context.store, omitted_ref)
    assert omitted.source_feasible_candidate_hashes == tuple(sorted((known_hash, unknown_hash)))
    assert omitted.eligibility_unknown_candidate_hashes == ()
    assert omitted.view_projections["global_feasible"].assessment.status == "denominator_limited"
    assert omitted.global_frontier == []
    assert {item.candidate_hash for item in omitted.candidate_frontier} == {
        known_hash,
        unknown_hash,
    }


def test_run_hierarchical_policy_search_rejects_runtime_legacy_inferred_bounds_config(
    execution_context,
    minimal_state,
) -> None:
    candidate = MagicMock()
    state = minimal_state.model_copy(deep=True)
    state.params["hierarchical_policy_search_config"] = {
        "require_explicit_parameter_bounds": False,
        "allow_legacy_shadow_inferred_bounds": True,
    }

    with (
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search._resolve_search_candidate",
            return_value=candidate,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search.HierarchicalPolicySearchAdapter.run_search",
            side_effect=AssertionError("legacy _derive_bounds path reached"),
        ),
    ):
        outcome = RunHierarchicalPolicySearchNode().execute(execution_context, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert "legacy inferred bounds" in outcome.error.message


def test_hierarchical_stage_b_absent_or_mismatched_eval_safety_refuses_without_evaluation(
    execution_context,
    minimal_state,
) -> None:
    """Stage B translates the production owner's typed refusal without evaluation work."""
    candidate = PolicyCandidateSchema.from_trinity_bundle(
        _bundle(), candidate_id="candidate_eval_safety_absent"
    )
    ok = NodeOutcome(status="ok", state=minimal_state)
    evaluation_work = MagicMock()

    with (
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search."
            "CompileFoundryNode.execute",
            return_value=ok,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search."
            "CompileCrossGraphEvidenceNode.execute",
            return_value=ok,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search."
            "ResolveParametersNode.execute",
            return_value=ok,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search."
            "RunCausalReadinessNode.execute",
            return_value=ok,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search."
            "RunSimulationNode.execute",
            return_value=ok,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search."
            "load_simulation_metrics",
            return_value={"policy_value": 1.0},
        ),
        patch(
            "polisyos.scientist.nodes.builtins.decide.policy_runtime_support."
            "_build_evidence_driven_simulation_metrics",
            evaluation_work,
        ),
    ):
        result = _evaluate_candidate_payload(
            execution_context,
            minimal_state,
            candidate_payload=candidate.model_dump(mode="json"),
            context={},
        )

    assert result["status"] == "rejected"
    assert result["blocked_reason"] == "eval_safety_blocked"
    assert result["details"]["blocker_codes"] == [
        "polisyos.eval_safety.execution_context_missing@1.0.0"
    ]
    assert evaluation_work.call_count == 0


def test_registered_policy_vector_transfer_refuses_unbound_source_units(
    execution_context,
) -> None:
    candidate = PolicyCandidateSchema.from_trinity_bundle(
        _bundle(), candidate_id="candidate_transfer_target"
    ).model_copy(update={"parameter_schedule": []})
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(
            max_structure_candidates=1,
            max_parameter_iterations=1,
            enable_hybrid_seeds=False,
        )
    )
    spec = coordinator.build_parameter_search_spec(candidate)
    parameter_name = next(iter(spec.parameter_paths))
    bound = spec.search_space.bounds[0]
    source_params = {parameter_name: (bound.lower + bound.upper) / 2.0}
    profile = BayesianSourceProfile(
        profile_kind="injected_optimizer",
        optimizer_fqn="tests.controlled_v5_source",
        optimizer_config_fingerprint="controlled-config",
        proposal_source="injected_optimizer",
        search_space_fingerprint=spec.search_space.sobol_space_fingerprint(),
        warm_start_eligible=False,
    )
    objective_spec = coordinator.build_optimizer_objective_spec(candidate)
    objective_template = ObjectiveStack().evaluate(PolicyEvaluationBundle(candidate=candidate))
    runtime_binding = {
        "evaluation_attempt_id": "candidate-transfer-source-attempt",
        "requested_draw_count": 0,
        "requested_draw_source": "candidate-transfer-fixture",
        "effective_estimation_config_sha256": "b" * 64,
    }
    simulation_results = {
        "objective_channels": {
            channel.name: channel.value for channel in objective_template.all_channels().values()
        },
        "metric_units": {},
        "feasible": objective_template.feasible,
        "blocking_reasons": list(objective_template.blocking_reasons),
        "bootstrap": runtime_binding,
    }
    objective_vector = objective_template.with_runtime_score_assessment(
        runtime_binding
    ).with_score_source_results(simulation_results)
    objective_values = objective_vector.as_legacy_objectives(simulation_results)
    source_evaluation = Evaluation(
        candidate_id="source_candidate",
        params=source_params,
        params_normalized=spec.search_space.normalize(source_params),
        objectives=objective_values,
        scalar_score=None,
        stage_a_passed=True,
        stage_b_result={
            "status": "ok",
            "simulation_results": simulation_results,
            "policy_evaluation": objective_vector.model_dump(mode="json"),
        },
        score_status=ObjectiveScoreStatus.NOT_ESTABLISHED,
        score_assessment=None,
        metadata={"warm_start_compatibility": profile.model_dump(mode="json")},
    )
    tenant_id = "controlled-tenant"
    execution_context.run.tenant_id = tenant_id
    source_fingerprint = RunFingerprint(
        run_id="v5_source_run",
        space_hash=profile.search_space_fingerprint,
        objective_names=objective_spec.objective_names,
        bounds={parameter_name: {"lower": bound.lower, "upper": bound.upper}},
        split="selection",
        units={},
        origin="controlled-v5-candidate-source",
        tenant_id=tenant_id,
        objective_directions={
            name: direction.value
            for name, direction in zip(
                objective_spec.objective_names, objective_spec.directions, strict=True
            )
        },
        objective_rule_specs=objective_spec.objective_rule_specs,
        embedding=[1.0, 0.0],
        num_evaluations=1,
    )
    # ObjectiveStack and the runtime metrics envelope have no source-owned unit
    # binding for these axes. A value/name/RunFingerprint self-claim cannot stand
    # in for that missing measurement basis, so reject before persisting history.
    assert source_fingerprint.objective_names
    vector_index = MagicMock()
    transfer_manager = TransferLearningManager(execution_context.store, vector_index)
    with patch.object(
        execution_context.store, "put_json", wraps=execution_context.store.put_json
    ) as persist_history:
        with pytest.raises(ValueError, match="explicitly supplied complete run fingerprint"):
            transfer_manager.register_run(source_fingerprint, [source_evaluation])
    persist_history.assert_not_called()
    vector_index.add.assert_not_called()


def _candidate_transfer_intent_payload(*, index_kind: str) -> dict[str, object]:
    return {
        "index_ref": {
            "artifact_id": "sha256:" + "0" * 64,
            "kind": index_kind,
            "media_type": "application/json",
        },
        "query_fingerprint": {
            "run_id": "source-run",
            "space_hash": "candidate-space",
            "objective_names": ["score"],
            "embedding": [1.0],
            "tenant_id": "controlled-tenant",
        },
    }


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(None, id="explicit-null"),
        pytest.param(False, id="explicit-false"),
        pytest.param([], id="list"),
        pytest.param("invalid", id="string"),
        pytest.param({}, id="empty-mapping"),
        pytest.param({"unknown": "field"}, id="unknown-field"),
        pytest.param(
            _candidate_transfer_intent_payload(index_kind="wrong.bundle"),
            id="wrong-index-ref-kind",
        ),
        pytest.param(
            {
                **_candidate_transfer_intent_payload(index_kind="vector_memory.bundle"),
                "unknown": "field",
            },
            id="valid-shaped-request-with-unknown-field",
        ),
    ],
)
def test_explicit_malformed_candidate_transfer_fails_before_missing_candidate_skip(
    execution_context,
    minimal_state,
    payload,
) -> None:
    state = minimal_state.model_copy(deep=True)
    state.params["policy_search_candidate_transfer"] = payload

    with patch(
        "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search."
        "_resolve_search_candidate",
        return_value=None,
    ) as resolve_candidate:
        outcome = RunHierarchicalPolicySearchNode().execute(execution_context, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert "Invalid policy_search_candidate_transfer intent" in outcome.error.message
    resolve_candidate.assert_not_called()


def test_valid_candidate_transfer_without_policy_input_fails_instead_of_skipping(
    execution_context,
    minimal_state,
) -> None:
    state = minimal_state.model_copy(deep=True)
    state.params["policy_search_candidate_transfer"] = _candidate_transfer_intent_payload(
        index_kind="vector_memory.bundle"
    )

    with patch(
        "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search."
        "_resolve_search_candidate",
        return_value=None,
    ) as resolve_candidate:
        outcome = RunHierarchicalPolicySearchNode().execute(execution_context, state)

    assert outcome.status == "fail"
    assert outcome.error is not None
    assert "requires a policy candidate or Lex bundle input" in outcome.error.message
    resolve_candidate.assert_called_once()


def test_absent_candidate_transfer_intent_preserves_missing_candidate_skip(
    execution_context,
    minimal_state,
) -> None:
    state = minimal_state.model_copy(deep=True)
    state.params.pop("policy_search_candidate_transfer", None)

    with patch(
        "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search."
        "_resolve_search_candidate",
        return_value=None,
    ) as resolve_candidate:
        outcome = RunHierarchicalPolicySearchNode().execute(execution_context, state)

    assert outcome.status == "skip"
    resolve_candidate.assert_called_once()


def test_hierarchical_producer_scope_fields_reconcile_from_emitted_context() -> None:
    candidate = PolicyCandidateSchema.from_trinity_bundle(
        _bundle(), candidate_id="hierarchical-domain-candidate"
    )
    runtime_context = HierarchicalPolicySearchAdapter().build_runtime_context(
        candidate,
        loop_id="hierarchical-domain-run",
        metadata={"domain": "fiscal"},
    )
    emitted_scope = runtime_context["policy_search_context"]
    assert emitted_scope["task_family"] == emitted_scope["policy_family"]
    assert emitted_scope["domain"] == "fiscal"

    resolved = resolve_transfer_context(context=runtime_context)
    assert resolved.task_family == emitted_scope["task_family"]
    assert resolved.domain == emitted_scope["domain"]

    for field_name, conflicting_value in (
        ("task_family", "discovery"),
        ("domain", "labor"),
    ):
        conflicting = {**runtime_context, field_name: conflicting_value}
        with pytest.raises(TransferScopeRefusedError):
            resolve_transfer_context(context=conflicting)


def test_hierarchical_candidate_ranking_refuses_legacy_scalar_without_goal_observation() -> None:
    available = PolicyCandidateSchema.from_trinity_bundle(
        _bundle(), candidate_id="available_candidate"
    )
    unavailable = PolicyCandidateSchema.from_trinity_bundle(
        _bundle(), candidate_id="unavailable_candidate"
    )
    source = {
        "gdp_change": 0.0,
        "budget_deficit": 0.0,
        "budget_deficit_objective_usable": True,
        "budget_deficit_objective_value": 0.0,
        "metric_units": {"gdp_change": "usd", "budget_deficit": "usd"},
    }
    assessment_result = _assess_default_search_objective(source, expected_unit="usd")
    assert assessment_result.score_status is ObjectiveScoreStatus.AVAILABLE
    assessment = assessment_result.score_assessment
    available_iteration = SimpleNamespace(
        score_status=ObjectiveScoreStatus.AVAILABLE,
        score_assessment=assessment,
        objective_value=0.0,
        candidate=available.model_dump(mode="json"),
        stage_b_result={"simulation_results": source},
        policy_evaluation=None,
        is_promising=True,
    )
    unavailable_iteration = SimpleNamespace(
        score_status=ObjectiveScoreStatus.UNAVAILABLE,
        score_assessment=None,
        objective_value=None,
        candidate=unavailable.model_dump(mode="json"),
        stage_b_result={"simulation_results": {"budget_deficit": 100.0}},
        policy_evaluation=None,
        is_promising=True,
    )
    accepted_unscored_structure = StructureCandidate(
        structure_id="unscored-structure",
        candidate=unavailable,
        candidate_hash=unavailable.candidate_hash(),
        policy_family="labor",
        source="fixture",
        accepted=True,
    )
    search_result = SimpleNamespace(
        state=SimpleNamespace(
            parameter_search_results={
                "available": SimpleNamespace(history=[available_iteration]),
                "unavailable": SimpleNamespace(history=[unavailable_iteration]),
            },
            structure_candidates=[accepted_unscored_structure],
        )
    )

    records = _iter_candidate_records(search_result)

    assert [record.candidate.candidate_id for record in records] == [
        "available_candidate",
        "unavailable_candidate",
    ]
    assert records[0].objective_value == 0.0
    assert records[1].objective_value is None
    # The available scalar is a default search score for fiscal metrics, while
    # this candidate declares employment_rate. Without a source-bound observation
    # for that actual goal, the original candidate must remain selected.
    assert _select_champion_candidate(search_result) is None

    # A correctly computed scalar cannot carry a policy that is missing the
    # capacity schedule for its new periodized cost.
    period_refused = PolicyCandidateSchema.model_validate(
        {
            **available.model_dump(mode="python"),
            "schema_version": "1.1",
            "budget_allocation": [
                BudgetAllocationEntry(
                    allocation_id="week_cost",
                    amount=MoneyValue(amount=Decimal(2), currency="USD", nominal_year=2026),
                    period_unit="week",
                    period_start=0,
                    period_count=1,
                    party_ref="service",
                )
            ],
        }
    )
    capacity_limited_result = SimpleNamespace(
        state=SimpleNamespace(
            parameter_search_results={
                "available": SimpleNamespace(
                    history=[
                        SimpleNamespace(
                            **{
                                **vars(available_iteration),
                                "candidate": period_refused.model_dump(mode="json"),
                            }
                        )
                    ]
                )
            },
            structure_candidates=[],
        )
    )
    assert _iter_candidate_records(capacity_limited_result)[0].objective_value == 0.0
    assert _select_champion_candidate(capacity_limited_result) is None

    # A legacy scalar remains admissible only when its exact source replay
    # matches. Changing the underlying observation removes it from ranking.
    changed_source_iteration = SimpleNamespace(
        score_status=ObjectiveScoreStatus.AVAILABLE,
        score_assessment=assessment,
        objective_value=0.0,
        candidate=available.model_dump(mode="json"),
        stage_b_result={"simulation_results": {**source, "gdp_change": 1.0}},
        policy_evaluation=None,
        is_promising=True,
    )
    changed_source_result = SimpleNamespace(
        state=SimpleNamespace(
            parameter_search_results={
                "changed": SimpleNamespace(history=[changed_source_iteration]),
            },
            structure_candidates=[],
        )
    )
    assert _iter_candidate_records(changed_source_result) == []
    assert _select_champion_candidate(changed_source_result) is None

    for invalid_payload, invalid_status in (
        (None, "invalid"),
        ({"schema_version": "unrecognized"}, "missing"),
        (None, "valid"),
        (None, "source_unverified"),
    ):
        lifecycle_blocked_iteration = SimpleNamespace(
            score_status=ObjectiveScoreStatus.AVAILABLE,
            score_assessment=assessment,
            objective_value=0.0,
            candidate=available.model_dump(mode="json"),
            stage_b_result={"simulation_results": source},
            policy_evaluation=invalid_payload,
            policy_evaluation_status=invalid_status,
            is_promising=True,
        )
        lifecycle_blocked_result = SimpleNamespace(
            state=SimpleNamespace(
                parameter_search_results={
                    "blocked": SimpleNamespace(history=[lifecycle_blocked_iteration]),
                },
                structure_candidates=[],
            )
        )
        assert _iter_candidate_records(lifecycle_blocked_result) == []
        assert _select_champion_candidate(lifecycle_blocked_result) is None

    embedded_invalid_iteration = SimpleNamespace(
        score_status=ObjectiveScoreStatus.AVAILABLE,
        score_assessment=assessment,
        objective_value=0.0,
        candidate=available.model_dump(mode="json"),
        stage_b_result={
            "simulation_results": source,
            "policy_evaluation": {"schema_version": "unrecognized"},
        },
        policy_evaluation=None,
        policy_evaluation_status="missing",
        is_promising=True,
    )
    embedded_invalid_result = SimpleNamespace(
        state=SimpleNamespace(
            parameter_search_results={
                "embedded-invalid": SimpleNamespace(history=[embedded_invalid_iteration]),
            },
            structure_candidates=[],
        )
    )
    assert _iter_candidate_records(embedded_invalid_result) == []
    assert _select_champion_candidate(embedded_invalid_result) is None

    all_unavailable = SimpleNamespace(
        state=SimpleNamespace(
            parameter_search_results={
                "unavailable": SimpleNamespace(history=[unavailable_iteration]),
            },
            structure_candidates=[accepted_unscored_structure],
        )
    )
    unavailable_records = _iter_candidate_records(all_unavailable)
    assert [record.candidate.candidate_id for record in unavailable_records] == [
        "unavailable_candidate"
    ]
    assert unavailable_records[0].objective_value is None
    assert _select_champion_candidate(all_unavailable) is None


def test_hierarchical_candidate_selection_respects_goal_and_preserves_ambiguity() -> None:
    def candidate_pair(
        *,
        objective_id: str,
        metric_id: str,
        direction: OptimizationDirection,
        target: Decimal | None = None,
    ) -> tuple[PolicyCandidateSchema, PolicyCandidateSchema]:
        return (
            _candidate_with_objective(
                "policy_a",
                objective_id=objective_id,
                metric_id=metric_id,
                direction=direction,
                target=target,
            ),
            _candidate_with_objective(
                "policy_b",
                objective_id=objective_id,
                metric_id=metric_id,
                direction=direction,
                target=target,
            ),
        )

    def choose(records: list[_CandidateEvaluationRecord]) -> PolicyCandidateSchema | None:
        with patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search."
            "_iter_candidate_records",
            return_value=records,
        ):
            return _select_champion_candidate(SimpleNamespace(state=SimpleNamespace()))

    # Plan card example: A has group outcomes (20, 100), B has (35, 85),
    # and both have total coverage 120. A total-only observation cannot arbitrate
    # their distribution, so neither candidate is promoted as the champion.
    total_a, total_b = candidate_pair(
        objective_id="coverage_goal",
        metric_id="total_coverage",
        direction=OptimizationDirection.MAXIMIZE,
        target=Decimal("120"),
    )
    total_records = [
        _rank_record(total_a, value=120.0, token=101),
        _rank_record(total_b, value=120.0, token=201),
    ]
    assert choose(total_records) is None

    # An explicit worst-group objective makes the card's 20 vs 35 distinction
    # comparable; maximizing that declared metric selects B.
    worst_a, worst_b = candidate_pair(
        objective_id="protect_worst_group",
        metric_id="minimum_group_coverage",
        direction=OptimizationDirection.MAXIMIZE,
        target=Decimal("30"),
    )
    worst_records = [
        _rank_record(worst_a, value=20.0, token=301),
        _rank_record(worst_b, value=35.0, token=401),
    ]
    assert choose(worst_records).candidate_id == "policy_b"

    # The same pair under an explicit cost-minimization goal selects A (4 vs 6).
    cost_a, cost_b = candidate_pair(
        objective_id="minimize_program_cost",
        metric_id="policy_cost",
        direction=OptimizationDirection.MINIMIZE,
    )
    cost_records = [
        _rank_record(cost_a, value=4.0, token=501),
        _rank_record(cost_b, value=6.0, token=601),
    ]
    assert choose(cost_records).candidate_id == "policy_a"

    missing = _CandidateEvaluationRecord(
        structure_id=total_a.candidate_id,
        candidate=total_a,
        evaluation=None,
        feasible=True,
        objective_value=120.0,
        metadata={},
    )
    assert _candidate_rank_key(missing) is None


def test_hierarchical_trinity_persistence_uses_validated_run_owner_context(tmp_path) -> None:
    tenant_id = "tenant-hierarchical-trinity"
    cell_id = "cell-hierarchical-trinity"
    base_store = FileSystemCAS(tmp_path / "tenant-cas")
    tenant_store = base_store.for_tenant(tenant_id, cell_id)
    bundle = _bundle()
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        registry_ref = tenant_store.put_json(
            {"registry": {}},
            PutOptions(kind="core.registry.bundle", media_type="application/json"),
            return_selected_profile=True,
        )
        run = RunContext.start(
            store=tenant_store,
            registry_bundle=registry_ref,
            run_id="R_hierarchical_trinity_owner",
            tenant_id=tenant_id,
            cell_id=cell_id,
            access_scope=None,
        )
        completed = False
        try:
            run.update_manifest(
                execution_profile="test",
                control_job_id="job_hierarchical_trinity_owner",
            )
            context = ExecutionContext(
                store=tenant_store,
                run=run,
                logger=logging.getLogger("test.hierarchical_trinity_owner"),
            )
            node_context = _node_facing_context(context)
            state = ExperimentState(run_id=run.run_manifest.run_id)

            selected_ref = _persist_trinity_bundle(node_context, bundle, state=state)
            manifest = tenant_store.get_manifest(selected_ref)
            assert manifest.tenant_context == ArtifactTenantContextInfo(
                tenant_id=tenant_id,
                cell_id=cell_id,
            )
            loaded_bundle = load_trinity_bundle_artifact(tenant_store, selected_ref)
            # ParamValue is opaque; compare the persisted JSON representation.
            assert loaded_bundle.model_dump(mode="json") == bundle.model_dump(mode="json")

            from polisyos.core.artifacts import input_ref_from_artifact_ref
            from polisyos.ir.model_layer.model_spec import ModelInputPortDeclarationRef

            role = "model_input_port_declaration"
            declaration = tenant_store.put_json(
                {"ports": []},
                PutOptions(kind="ir.model_input_port_declaration", media_type="application/json"),
                return_selected_profile=True,
            )
            updated = bundle.model_copy(
                update={
                    "model_spec": bundle.model_spec.model_copy(
                        update={
                            "schema_version": "1.1",
                            "model_input_port_declaration_ref": ModelInputPortDeclarationRef(
                                artifact_id=str(declaration.artifact_id),
                                manifest_profile_sha256=declaration.manifest_profile_sha256,
                            ),
                        }
                    )
                }
            )
            expected = input_ref_from_artifact_ref(declaration, role=role)
            for parent in (None, declaration):
                if parent is not None:
                    state.inputs[role] = parent
                derivative = _persist_trinity_bundle(node_context, updated, state=state)
                edges = tenant_store.get_manifest(derivative).inputs
                assert [edge for edge in edges if edge.role == role] == [expected]
            state.inputs[role] = registry_ref
            with pytest.raises(ValueError, match="search_model_input_port_declaration_mismatch"):
                _persist_trinity_bundle(node_context, updated, state=state)

            run.add_output(selected_ref)
            completed = True
        finally:
            run.finalize(status="ok" if completed else "failed")


def test_hierarchical_trinity_persistence_refuses_job_without_owner_scope_before_write(
    tmp_path,
) -> None:
    from unittest.mock import patch

    base_store = FileSystemCAS(tmp_path / "unscoped-cas")
    registry_ref = base_store.put_json(
        {"registry": {}},
        PutOptions(kind="core.registry.bundle", media_type="application/json"),
        return_selected_profile=True,
    )
    run = RunContext.start(
        store=base_store,
        registry_bundle=registry_ref,
        run_id="R_hierarchical_trinity_unscoped_job",
        access_scope=None,
    )
    try:
        run.update_manifest(control_job_id="job_hierarchical_trinity_unscoped")
        context = ExecutionContext(
            store=base_store,
            run=run,
            logger=logging.getLogger("test.hierarchical_trinity_owner_refusal"),
        )
        state = ExperimentState(run_id=run.run_manifest.run_id)
        with patch("polisyos.ir.trinity.loaders.persist_trinity_bundle_artifact") as writer:
            with pytest.raises(
                ValueError,
                match="run_owner_control_job_tenant_context_not_established",
            ):
                _persist_trinity_bundle(context, _bundle(), state=state)
            writer.assert_not_called()
    finally:
        run.finalize(status="failed")


def test_legacy_candidate_transfer_continues_cold_with_persisted_limitation(
    execution_context, minimal_state, artifact_ref_factory, monkeypatch
) -> None:
    pytest.importorskip("hnswlib")
    import polisyos.scientist.agent.vector_memory as vector_module

    source = vector_module.VectorMemoryStore(dim=2, max_elements=4)
    source.add("source", [1.0, 0.0], {"source": "fixture"})
    legacy = source.save_to_artifact(execution_context.store)
    candidate = PolicyCandidateSchema.from_trinity_bundle(_bundle(), candidate_id="cold-target")
    spec = HierarchicalSearchCoordinator().build_optimizer_objective_spec(candidate)
    execution_context.run.tenant_id = "controlled-tenant"
    state = minimal_state.model_copy(deep=True)
    loop_id = str(state.params.get("policy_loop_id") or f"{state.run_id}:policy_search")
    state.params["policy_search_candidate_transfer"] = {
        "index_ref": legacy.model_dump(mode="json"),
        "query_fingerprint": {
            "run_id": loop_id,
            "space_hash": "controlled-space",
            "objective_names": spec.objective_names,
            "objective_directions": dict(
                zip(spec.objective_names, [d.value for d in spec.directions], strict=True)
            ),
            "objective_rule_specs": spec.objective_rule_specs,
            "embedding": [1.0, 0.0],
            "tenant_id": "controlled-tenant",
        },
    }
    candidate_hash = candidate.candidate_hash()
    search_result = SimpleNamespace(
        state=SimpleNamespace(
            structure_candidates=[
                SimpleNamespace(
                    structure_id="cold",
                    candidate=candidate,
                    accepted=True,
                    candidate_hash=candidate_hash,
                    metadata={},
                )
            ],
            parameter_search_results={},
        ),
        model_dump=lambda mode="json": {"status": "candidate_only"},
    )

    def forbidden_index(*_args, **_kwargs):
        raise AssertionError("legacy transfer must not construct or load a native index")

    class NoNativeModule:
        Index = staticmethod(forbidden_index)

    monkeypatch.setattr(vector_module, "hnswlib", NoNativeModule())
    with (
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search._resolve_search_candidate",
            return_value=candidate,
        ),
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search.HierarchicalPolicySearchAdapter.run_search",
            return_value=search_result,
        ) as run_search,
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search._persist_trinity_bundle",
            return_value=artifact_ref_factory(kind="ir.trinity_bundle"),
        ),
    ):
        outcome = RunHierarchicalPolicySearchNode().execute(execution_context, state)
    assert outcome.status == "ok"
    assert run_search.call_args.kwargs["candidate_only_seed_evaluations"] is None
    limitation = {
        "status": "limited",
        "reason": "unversioned_bundle_not_admitted",
        "continuation": "cold_search",
    }
    assert outcome.state.params["policy_search_result"]["transfer_limitation"] == limitation
    assert [event.code for event in outcome.events] == ["policy_search.transfer_limited"]
    report_ref = outcome.state.artifacts_index[ARTIFACT_POLICY_FRONTIER_REPORT_REF]
    report = load_policy_frontier_report(FileSystemCAS(execution_context.store.root), report_ref)
    assert report.metadata["transfer_limitation"] == limitation


def test_ordinary_search_trials_keep_compiler_writes_out_of_the_parent(
    execution_context, minimal_state, monkeypatch
) -> None:
    """Exercise the dispatched Stage B callback under the real outer write scope."""
    from polisyos.scientist.nodes.builtins.planning import run_hierarchical_policy_search as search

    node = RunHierarchicalPolicySearchNode()
    candidate = PolicyCandidateSchema.from_trinity_bundle(_bundle())
    base = minimal_state.model_copy(deep=True)
    base.params["policy_candidate_schema"] = candidate.model_dump(mode="json")
    parent = real_branch_state(
        base, write_paths=node.spec.state_writes, enforce_write_scope=True
    ).state
    before = parent.model_dump(mode="python")
    trials = []

    class ReachedCompile(Exception):
        pass

    def check_trial(_self, _ctx, state):
        assert state is not parent
        assert "trinity_bundle_ref" in state.inputs
        assert "previous_trial" not in state.artifacts_index
        state.artifacts_index["previous_trial"] = state.inputs["trinity_bundle_ref"]
        trials.append(state)
        raise ReachedCompile

    def run_trials(_self, selected, *, stage_b_evaluator, **kwargs):
        for _ in range(2):
            with pytest.raises(ReachedCompile):
                stage_b_evaluator(selected.as_search_payload(), {})
        raise ReachedCompile

    monkeypatch.setattr(search.CompileFoundryNode, "execute", check_trial)
    monkeypatch.setattr(search.HierarchicalPolicySearchAdapter, "run_search", run_trials)
    with pytest.raises(ReachedCompile):
        node.execute(execution_context, parent)
    assert len(trials) == 2 and trials[0] is not trials[1]
    assert parent.model_dump(mode="python") == before
    with pytest.raises(ValueError, match="nested branch cannot broaden"):
        real_branch_state(parent, write_paths=("artifacts_index.previous_trial",))


def test_finite_stress_trial_is_independent_of_blueprint_producer_state(
    execution_context,
    minimal_state,
) -> None:
    """The real Stage B state preparation can only write in its trial workspace."""
    from polisyos.core.artifacts import ArtifactRef
    from polisyos.core.registry import build_default_registry_bundle
    from polisyos.scientist.nodes.builtins.decide.run_policy_blueprint_runtime import (
        RunPolicyBlueprintRuntimeNode,
    )
    from polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search import (
        _independent_policy_trial_state,
    )

    store = execution_context.store
    registry = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
    snapshot = store.put_json(
        {"basis": "test world input"},
        PutOptions(kind="fabric.data_snapshot", media_type="application/json"),
        return_selected_profile=True,
    )
    original = _bundle()
    selected_model = original.model_spec.model_copy(
        update={
            "data_snapshot_ref": str(snapshot.artifact_id),
            "registry_bundle_ref": str(registry.artifact_id),
        }
    )
    candidate = PolicyCandidateSchema.from_trinity_bundle(
        original.model_copy(update={"model_spec": selected_model})
    )
    baseline = minimal_state.model_copy(deep=True)
    baseline.inputs["data_snapshot_ref"] = snapshot
    baseline.inputs["registry_bundle_ref"] = registry
    parent = real_branch_state(
        baseline,
        write_paths=RunPolicyBlueprintRuntimeNode().spec.state_writes,
        enforce_write_scope=True,
    ).state
    before = parent.model_dump(mode="python")

    def prepare_stage_b(workspace):
        return _evaluate_candidate_payload(
            execution_context,
            workspace,
            candidate_payload=candidate.as_search_payload(),
            context={},
            capture_stress_execution=True,
        )

    with pytest.raises(
        ValueError, match="nested branch cannot broaden active producer write scope"
    ):
        prepare_stage_b(parent)

    class ReachedCompile(Exception):
        """Stop after inspecting the actual canonical Stage B input."""

    def assert_compiler_input(_ctx, state):
        assert state is not parent
        assert "policy_candidate_schema" in state.params
        trinity_ref = state.inputs["trinity_bundle_ref"]
        assert trinity_ref.manifest_profile_sha256
        (candidate_edge,) = store.get_manifest(trinity_ref).inputs
        assert candidate_edge.role == "policy_candidate"
        candidate_ref = ArtifactRef(
            artifact_id=candidate_edge.artifact_id,
            kind="scientist.policy_design.candidate",
            media_type="application/json",
            manifest_profile_sha256=candidate_edge.manifest_profile_sha256,
        )
        assert {
            edge.role: (edge.artifact_id, edge.manifest_profile_sha256)
            for edge in store.get_manifest(candidate_ref).inputs
        } == {
            "world_model_data_snapshot": (snapshot.artifact_id, snapshot.manifest_profile_sha256),
            "world_model_registry": (registry.artifact_id, registry.manifest_profile_sha256),
        }
        raise ReachedCompile

    with (
        patch(
            "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search."
            "CompileFoundryNode.execute",
            side_effect=assert_compiler_input,
        ),
        pytest.raises(ReachedCompile),
    ):
        prepare_stage_b(_independent_policy_trial_state(parent))

    assert parent.model_dump(mode="python") == before


def test_stage_b_refuses_period_overspend_before_compiling(
    execution_context, minimal_state
) -> None:
    """A sub-float budget difference prevents native dispatch and remains visible."""
    base = PolicyCandidateSchema.from_trinity_bundle(_bundle())

    def money(value: str) -> MoneyValue:
        return MoneyValue(amount=Decimal(value), currency="USD", nominal_year=2026)

    candidate = PolicyCandidateSchema.model_validate(
        {
            **base.model_dump(mode="python"),
            "schema_version": "1.1",
            "budget_allocation": [
                BudgetAllocationEntry(
                    allocation_id="staff_cost",
                    amount=money("10.000000000000000001"),
                    party_ref="service",
                    period_unit="week",
                    period_start=1,
                    period_count=1,
                )
            ],
            "period_capacity_schedule": [
                BudgetPeriodCapacity(
                    capacity_id="service_week_1",
                    party_ref="service",
                    period_unit="week",
                    period_index=1,
                    amount=money("10"),
                )
            ],
        }
    )
    with patch(
        "polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search."
        "CompileFoundryNode.execute",
        side_effect=AssertionError("capacity-refused candidate reached compilation"),
    ):
        result = _evaluate_candidate_payload(
            execution_context,
            minimal_state,
            candidate_payload=candidate.as_search_payload(),
            context={},
        )

    assert result["status"] == "rejected"
    assert result["blocked_reason"] == "program_period_capacity_exceeded"
    assert result["details"] == {
        "reason": None,
        "period_unit": "week",
        "period_index": 1,
        "load": "10.000000000000000001",
        "capacity": "10",
        "party_ref": "service",
    }
    gate = result["policy_evaluation"]["hard_constraints"]["program_period_capacity_constraint"]
    # The exact excess above must remain visible to float-only consumers.
    assert gate["value"] == math.nextafter(1.0, math.inf)
    assert gate["status"] == "violated"
