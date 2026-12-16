from __future__ import annotations

import logging

from polisyos.core.artifacts import ensure_ir_artifact_store
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.contracts.foundry import Metrics
from polisyos.core.governance.passes.base import IssueSeverity, PassContext
from polisyos.core.governance.profiles import ValidationProfile
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.ir.analytics.normative_arbitration import (
    ArbitrationOption,
    NormativeAuditStatus,
    NormativeModelCompleteness,
    NormativeProvenance,
    load_normative_arbitration_result,
    persist_normative_arbitration_result,
)
from polisyos.ir.governance.problem_frame import (
    ConstraintSpec,
    NormativeArbitrationPolicy,
    NormativeFrame,
    NormativeOutcomeChannel,
    ProblemDomain,
    ProblemFrame,
    StakeholderOutcomeBinding,
    StakeholderRightSpec,
    StakeholderSpec,
    StakeholderUtilityTerm,
    UtilityDirection,
)
from polisyos.ir.model_layer.types import EntityType
from polisyos.scientist.governance.passes.normative_arbitration_pass import (
    NormativeArbitrationPass,
)
from polisyos.scientist.nodes.builtins.governance.normative_arbitration_calculations import (
    _audit_hard_constraints,
    _audit_rights,
    _compute_stakeholder_utilities,
    _evaluate_policies,
    _resolve_binding_values,
    _resolve_model_completeness,
)
from polisyos.scientist.nodes.builtins.governance.run_normative_arbitration import (
    calculate_normative_arbitration,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext


def test_calculations_preserve_utility_rights_and_unevaluated_status_mix(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    registry_bundle = build_default_registry_bundle(store).bundle_ref
    run = RunContext.start(
        store=store,
        registry_bundle=registry_bundle,
        run_id="R_normative_calculations",
    )
    ctx = ExecutionContext(
        store=store,
        run=run,
        logger=logging.getLogger("test.normative.calculations"),
    )

    frame = NormativeFrame(
        enabled_policies=[
            NormativeArbitrationPolicy.LEXICOGRAPHIC_RIGHTS,
            NormativeArbitrationPolicy.WEIGHTED_WELFARE,
            NormativeArbitrationPolicy.MAX_MIN_HARM,
            NormativeArbitrationPolicy.PARETO_FILTER,
        ],
        stakeholder_bindings=[
            StakeholderOutcomeBinding(
                binding_id="worker_outcome",
                stakeholder_id="workers",
                channel=NormativeOutcomeChannel.SIMULATION_METRIC,
                outcome_key="worker_impact",
            ),
            StakeholderOutcomeBinding(
                binding_id="owner_outcome",
                stakeholder_id="owners",
                channel=NormativeOutcomeChannel.SIMULATION_METRIC,
                outcome_key="owner_impact",
            ),
            StakeholderOutcomeBinding(
                binding_id="missing_outcome",
                stakeholder_id="workers",
                channel=NormativeOutcomeChannel.SIMULATION_METRIC,
                outcome_key="missing_metric",
            ),
            StakeholderOutcomeBinding(
                binding_id="nonfinite_outcome",
                stakeholder_id="owners",
                channel=NormativeOutcomeChannel.SIMULATION_METRIC,
                outcome_key="nonfinite_metric",
            ),
        ],
        utility_terms=[
            StakeholderUtilityTerm(
                term_id="worker_utility",
                stakeholder_id="workers",
                binding_refs=["worker_outcome"],
                direction=UtilityDirection.MAXIMIZE,
                coefficient=1,
                welfare_weight=1,
            ),
            StakeholderUtilityTerm(
                term_id="owner_utility",
                stakeholder_id="owners",
                binding_refs=["owner_outcome"],
                direction=UtilityDirection.MINIMIZE,
                coefficient=2,
                welfare_weight=3,
            ),
        ],
        rights_catalog=[
            StakeholderRightSpec(
                right_id="worker_non_loss",
                stakeholder_id="workers",
                binding_ref="worker_outcome",
                operator=">=",
                threshold=0,
            ),
            StakeholderRightSpec(
                right_id="owner_soft_target",
                stakeholder_id="owners",
                binding_ref="owner_outcome",
                operator=">=",
                threshold=-2,
                hard=False,
            ),
            StakeholderRightSpec(
                right_id="owner_floor_satisfied",
                stakeholder_id="owners",
                binding_ref="owner_outcome",
                operator=">=",
                threshold=-4,
            ),
            StakeholderRightSpec(
                right_id="worker_type_mismatch",
                stakeholder_id="workers",
                binding_ref="worker_outcome",
                operator=">=",
                threshold="unavailable",
            ),
            StakeholderRightSpec(
                right_id="missing_right_binding",
                stakeholder_id="workers",
                binding_ref="missing_outcome",
                operator=">=",
                threshold=0,
            ),
        ],
        hard_constraint_refs=["budget_limit", "missing_metric_limit"],
    )
    problem_frame = ProblemFrame(
        problem_id="normative_calculation_problem",
        domain=ProblemDomain.SOCIAL,
        stakeholders=[
            StakeholderSpec(
                stakeholder_id="workers",
                entity_type=EntityType.AGENT,
            ),
            StakeholderSpec(
                stakeholder_id="owners",
                entity_type=EntityType.AGENT,
            ),
        ],
        hard_constraints=[
            ConstraintSpec(
                constraint_id="budget_limit",
                value=10,
                slot_id="budget",
                operator="<=",
            ),
            ConstraintSpec(
                constraint_id="missing_metric_limit",
                value=10,
                slot_id="missing_budget_metric",
                operator="<=",
            ),
        ],
        normative_frame=frame,
    )

    binding_values, binding_warnings = _resolve_binding_values(
        ctx=ctx,
        frame=frame,
        problem_frame=problem_frame,
        metrics=Metrics(
            values={
                "worker_impact": -2.0,
                "owner_impact": -3.0,
                "nonfinite_metric": "nan",
                "budget": 8,
            }
        ),
        simulation_result=None,
        simulation_result_ref=None,
        distributional_report=None,
    )

    assert set(binding_values) == {"worker_outcome", "owner_outcome"}
    assert binding_warnings == [
        "missing_binding_value:missing_outcome",
        "missing_binding_value:nonfinite_outcome",
    ]

    utilities, utility_warnings = _compute_stakeholder_utilities(
        problem_frame=problem_frame,
        frame=frame,
        binding_values=binding_values,
    )
    utility_by_id = {item.stakeholder_id: item for item in utilities}
    assert utility_warnings == []
    assert utility_by_id["workers"].delta_utility == -2.0
    assert utility_by_id["workers"].welfare_weight == 1.0
    assert utility_by_id["owners"].delta_utility == 6.0
    assert utility_by_id["owners"].welfare_weight == 3.0

    rights_audit, rights_warnings = _audit_rights(
        problem_frame=problem_frame,
        frame=frame,
        binding_values=binding_values,
        utility_summaries=utilities,
    )
    rights_by_id = {item.right_id: item for item in rights_audit}
    assert rights_by_id["worker_non_loss"].status == NormativeAuditStatus.VIOLATED
    assert rights_by_id["owner_soft_target"].status == NormativeAuditStatus.VIOLATED
    assert "soft_right" in rights_by_id["owner_soft_target"].notes
    assert rights_by_id["owner_floor_satisfied"].status == NormativeAuditStatus.SATISFIED
    assert rights_by_id["worker_type_mismatch"].status == NormativeAuditStatus.UNEVALUATED
    assert rights_by_id["worker_type_mismatch"].notes == ["comparison_type_mismatch"]
    assert rights_by_id["missing_right_binding"].status == NormativeAuditStatus.UNEVALUATED
    assert rights_warnings == [
        "unevaluable_right:worker_type_mismatch",
        "missing_right_binding:missing_right_binding",
    ]

    hard_audit, hard_warnings = _audit_hard_constraints(
        problem_frame=problem_frame,
        frame=frame,
        metrics=Metrics(values={"budget": 8}),
    )
    hard_by_id = {item.constraint_id: item for item in hard_audit}
    assert hard_by_id["budget_limit"].status == NormativeAuditStatus.SATISFIED
    assert hard_by_id["missing_metric_limit"].status == NormativeAuditStatus.UNEVALUATED
    assert hard_by_id["missing_metric_limit"].notes == ["proposal_value_missing"]
    assert hard_warnings == ["unevaluable_hard_constraint:missing_metric_limit"]

    completeness = _resolve_model_completeness(
        source="declared",
        warnings=[*binding_warnings, *rights_warnings, *hard_warnings],
        rights_audit=rights_audit,
        hard_constraint_audit=hard_audit,
    )
    assert completeness == NormativeModelCompleteness.PARTIAL

    outcomes = _evaluate_policies(
        frame=frame,
        utility_summaries=utilities,
        rights_audit=rights_audit,
        hard_constraint_audit=hard_audit,
    )
    outcome_by_policy = {item.policy: item for item in outcomes}
    assert outcome_by_policy[NormativeArbitrationPolicy.LEXICOGRAPHIC_RIGHTS].selected_option == (
        ArbitrationOption.BASELINE
    )
    assert outcome_by_policy[NormativeArbitrationPolicy.WEIGHTED_WELFARE].selected_option == (
        ArbitrationOption.PROPOSAL
    )
    assert outcome_by_policy[NormativeArbitrationPolicy.MAX_MIN_HARM].selected_option == (
        ArbitrationOption.BASELINE
    )
    assert outcome_by_policy[NormativeArbitrationPolicy.PARETO_FILTER].selected_option == (
        ArbitrationOption.BASELINE
    )

    soft_only_outcomes = _evaluate_policies(
        frame=frame,
        utility_summaries=utilities,
        rights_audit=[item for item in rights_audit if item.right_id != "worker_non_loss"],
        hard_constraint_audit=[hard_by_id["budget_limit"]],
    )
    soft_only_lexicographic = next(
        item
        for item in soft_only_outcomes
        if item.policy == NormativeArbitrationPolicy.LEXICOGRAPHIC_RIGHTS
    )
    assert soft_only_lexicographic.selected_option == ArbitrationOption.PROPOSAL


def test_hard_cap_weight_boundary_preserves_pairwise_options_through_persisted_pass(
    tmp_path,
) -> None:
    cas_store = FileSystemCAS(tmp_path)
    store = ensure_ir_artifact_store(cas_store)

    def evaluate(*, hard_limit: int, worker_weight: int):
        # This explicit frame is a synthetic comparison input, not an issuer mandate.
        normative_frame = NormativeFrame(
            enabled_policies=[
                NormativeArbitrationPolicy.LEXICOGRAPHIC_RIGHTS,
                NormativeArbitrationPolicy.WEIGHTED_WELFARE,
                NormativeArbitrationPolicy.PARETO_FILTER,
            ],
            stakeholder_bindings=[
                StakeholderOutcomeBinding(
                    binding_id="worker_outcome",
                    stakeholder_id="workers",
                    channel=NormativeOutcomeChannel.SIMULATION_METRIC,
                    outcome_key="worker_impact",
                ),
                StakeholderOutcomeBinding(
                    binding_id="owner_outcome",
                    stakeholder_id="owners",
                    channel=NormativeOutcomeChannel.SIMULATION_METRIC,
                    outcome_key="owner_impact",
                ),
            ],
            utility_terms=[
                StakeholderUtilityTerm(
                    term_id="worker_utility",
                    stakeholder_id="workers",
                    binding_refs=["worker_outcome"],
                    direction=UtilityDirection.MAXIMIZE,
                    welfare_weight=worker_weight,
                ),
                StakeholderUtilityTerm(
                    term_id="owner_utility",
                    stakeholder_id="owners",
                    binding_refs=["owner_outcome"],
                    direction=UtilityDirection.MAXIMIZE,
                    welfare_weight=3,
                ),
            ],
            rights_catalog=[
                StakeholderRightSpec(
                    right_id="worker_non_loss_floor",
                    stakeholder_id="workers",
                    binding_ref="worker_outcome",
                    operator=">=",
                    threshold=-3,
                )
            ],
            hard_constraint_refs=["budget_limit"],
        )
        problem_frame = ProblemFrame(
            problem_id="normative_decision_problem",
            domain=ProblemDomain.SOCIAL,
            stakeholders=[
                StakeholderSpec(stakeholder_id="workers", entity_type=EntityType.AGENT),
                StakeholderSpec(stakeholder_id="owners", entity_type=EntityType.AGENT),
            ],
            hard_constraints=[
                ConstraintSpec(
                    constraint_id="budget_limit",
                    value=hard_limit,
                    slot_id="budget",
                    operator="<=",
                )
            ],
            normative_frame=normative_frame,
        )
        return calculate_normative_arbitration(
            problem_frame=problem_frame,
            provenance=NormativeProvenance(),
            ctx=None,
            metrics=Metrics(values={"worker_impact": -2.0, "owner_impact": 6.0, "budget": 11.0}),
            simulation_result=None,
            simulation_result_ref=None,
            distributional_report=None,
        )

    def policy_outcome(result, policy):
        return next(item for item in result.policy_outcomes if item.policy == policy)

    def selected(result, policy):
        return policy_outcome(result, policy).selected_option

    def pairwise_outcomes(result):
        return {item.option: item.binding_values for item in result.option_matrix}

    expected_pairwise = {
        ArbitrationOption.BASELINE: {"worker_outcome": 0.0, "owner_outcome": 0.0},
        ArbitrationOption.PROPOSAL: {"worker_outcome": -2.0, "owner_outcome": 6.0},
    }
    over_cap = evaluate(hard_limit=10, worker_weight=1)
    assert over_cap.model_completeness == NormativeModelCompleteness.COMPLETE
    assert over_cap.selected_option == ArbitrationOption.BASELINE
    assert selected(over_cap, NormativeArbitrationPolicy.WEIGHTED_WELFARE) == (
        ArbitrationOption.PROPOSAL
    )
    assert selected(over_cap, NormativeArbitrationPolicy.PARETO_FILTER) == (
        ArbitrationOption.BASELINE
    )
    assert pairwise_outcomes(over_cap) == expected_pairwise
    assert over_cap.rights_audit[0].status == NormativeAuditStatus.SATISFIED
    assert (
        policy_outcome(over_cap, NormativeArbitrationPolicy.WEIGHTED_WELFARE).metrics[
            "weighted_delta"
        ]
        == 16.0
    )
    assert over_cap.hard_constraint_audit[0].status == NormativeAuditStatus.VIOLATED
    assert over_cap.hard_constraint_audit[0].threshold == 10
    assert over_cap.hard_constraint_audit[0].proposal_value == 11

    result_ref = persist_normative_arbitration_result(store, over_cap)
    reloaded = load_normative_arbitration_result(store, result_ref)
    assert reloaded == over_cap
    pass_context = PassContext(
        ir=None,
        state={
            "_store": cas_store,
            "artifacts_index": {"normative_arbitration_result_ref": result_ref},
        },
        registry_bundle=None,
        profile=ValidationProfile.strict(),
        run_id="R_normative_decision",
    )
    issues = NormativeArbitrationPass().validate(pass_context)
    assert [
        (item.code, item.severity) for item in issues if item.severity is IssueSeverity.BLOCKER
    ] == [("NORMATIVE_HARD_CONSTRAINT_VIOLATION", IssueSeverity.BLOCKER)]

    at_limit = evaluate(hard_limit=11, worker_weight=1)
    assert at_limit.hard_constraint_audit[0].status == NormativeAuditStatus.SATISFIED
    assert (
        at_limit.hard_constraint_audit[0].threshold
        == at_limit.hard_constraint_audit[0].proposal_value
    )
    assert at_limit.selected_option == ArbitrationOption.PROPOSAL
    assert selected(at_limit, NormativeArbitrationPolicy.PARETO_FILTER) == (
        ArbitrationOption.BASELINE
    )
    assert pairwise_outcomes(at_limit) == expected_pairwise

    weight_tie = evaluate(hard_limit=11, worker_weight=9)
    assert weight_tie.selected_option == ArbitrationOption.INDETERMINATE
    assert selected(weight_tie, NormativeArbitrationPolicy.WEIGHTED_WELFARE) == (
        ArbitrationOption.INDETERMINATE
    )
    assert (
        policy_outcome(weight_tie, NormativeArbitrationPolicy.WEIGHTED_WELFARE).metrics[
            "weighted_delta"
        ]
        == 0.0
    )
    assert selected(weight_tie, NormativeArbitrationPolicy.PARETO_FILTER) == (
        ArbitrationOption.BASELINE
    )
    assert pairwise_outcomes(weight_tie) == expected_pairwise

    # Moving one unit above the crossing reverses the conditional score.
    above = evaluate(hard_limit=11, worker_weight=10)
    assert pairwise_outcomes(above) == expected_pairwise
    assert above.selected_option == ArbitrationOption.BASELINE
    weighted = policy_outcome(above, NormativeArbitrationPolicy.WEIGHTED_WELFARE)
    assert weighted.metrics["weighted_delta"] == -2.0
    assert weighted.selected_option == ArbitrationOption.BASELINE
