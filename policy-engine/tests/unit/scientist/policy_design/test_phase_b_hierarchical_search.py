from __future__ import annotations

import pytest

from polisyos.ir.kernel.values import CountValue
from polisyos.scientist.methods.search.contracts import CandidateProposal
from polisyos.scientist.methods.search.frontier import materialize_candidate_proposal
from polisyos.scientist.methods.search.pareto_registry import ParetoRegistry
from polisyos.scientist.methods.search.readiness import DecisionReadiness, DecisionReadinessContract
from polisyos.scientist.methods.search.strategies.adapter import StrategyAdapter
from polisyos.scientist.methods.search.strategies.random import RandomSearchStrategy
from polisyos.scientist.methods.search.transfer_context import TransferContext
from polisyos.scientist.policy_design.objectives import ObjectiveStack, PolicyEvaluationBundle
from polisyos.scientist.policy_design.output import (
    ChampionPolicyDossier,
    ConstraintSatisfactionEntry,
    ConstraintSatisfactionReport,
    SubgroupImpactReport,
    UncertaintyReport,
)
from polisyos.scientist.policy_design.schema import FallbackVariant, PolicyCandidateSchema
from polisyos.scientist.policy_design.search import (
    HierarchicalSearchConfig,
    HierarchicalSearchCoordinator,
    PolicyParameterCodec,
    StructureCandidate,
    derive_phase2_parameter_bounds,
)
from polisyos.scientist.policy_design.translator import TranslatorInputBundle

from .test_phase_b_output import _candidate, _evaluation_vector


def test_generate_structure_candidates_includes_deterministic_variants() -> None:
    candidate = _candidate()
    fallback = candidate.model_copy(update={"candidate_id": "candidate_policy_fallback"})
    candidate = candidate.model_copy(
        update={
            "fallback_variants": [
                FallbackVariant(
                    variant_id="fallback_1",
                    trinity_bundle=fallback.trinity_bundle,
                    notes=[],
                )
            ]
        }
    )
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(
            enable_hybrid_seeds=False,
            require_explicit_parameter_bounds=False,
            allow_legacy_shadow_inferred_bounds=True,
        )
    )

    structures = coordinator.generate_structure_candidates(candidate)

    assert any(item.source == "deterministic_base" for item in structures)
    assert any(item.source == "fallback_variant" for item in structures)
    assert any(item.source == "rollout_mutation" for item in structures)


def test_build_parameter_search_spec_extracts_bounds_and_paths() -> None:
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(
            enable_hybrid_seeds=False,
            require_explicit_parameter_bounds=False,
            allow_legacy_shadow_inferred_bounds=True,
        )
    )
    spec = coordinator.build_parameter_search_spec(_candidate())

    assert "tax_rate" in spec.parameter_paths
    assert any(
        bound.name == "tax_rate" and bound.lower == 0.05 and bound.upper == 0.2
        for bound in spec.search_space.bounds
    )
    assert any(bound.name.startswith("schedule::") for bound in spec.search_space.bounds)


def test_explicit_schedule_search_reuses_referenced_parameter_bounds() -> None:
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(
            enable_hybrid_seeds=False,
            require_explicit_parameter_bounds=True,
        )
    )

    spec = coordinator.build_parameter_search_spec(_candidate())

    assert any(
        bound.name == "schedule::schedule_tax_rate" and bound.lower == 0.05 and bound.upper == 0.2
        for bound in spec.search_space.bounds
    )


def _integer_parameter_candidate(
    lower: int, upper: int, typed_count: bool
) -> PolicyCandidateSchema:
    default = CountValue(value=lower, label="eligible units") if typed_count else lower
    trinity = _candidate().trinity_bundle
    policy = trinity.policy_spec
    parameter = policy.parameters[0].model_copy(
        update={
            "param_id": "eligibility_count",
            "param_path": "count",
            "default_value": default,
            "min_value": lower,
            "max_value": upper,
        }
    )
    intervention = policy.interventions[0].model_copy(update={"params": {"count": default}})
    policy = policy.model_copy(
        update={
            "parameters": [parameter],
            "interventions": [intervention, *policy.interventions[1:]],
        }
    )
    return PolicyCandidateSchema.from_trinity_bundle(
        trinity.model_copy(update={"policy_spec": policy})
    )


@pytest.mark.parametrize("typed_count", [False, True], ids=["integer", "count"])
def test_integer_parameter_proposals_survive_codec_and_wire(typed_count: bool) -> None:
    lower, upper = 2**53 - 4, 2**53 - 1
    candidate = _integer_parameter_candidate(lower, upper, typed_count)
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(enable_hybrid_seeds=False)
    )
    spec = coordinator.build_parameter_search_spec(candidate)
    codec = PolicyParameterCodec(spec.parameter_paths, spec.template_values)
    adapter = StrategyAdapter(
        RandomSearchStrategy(spec.search_space, seed=1),
        spec.search_space,
        codec=codec,
        canonical_template=candidate,
    )
    context = {"candidate_template": candidate.as_search_payload()}

    evaluated = []
    for _ in range(2):
        proposal = adapter.generate_proposal([], None, context)
        reopened = CandidateProposal.model_validate_json(proposal.model_dump_json())
        evaluated.append(materialize_candidate_proposal(reopened))

    # Python RNG seed 1 and a three-unit span choose the offsets (0, 3), (2, 1).
    first, second = evaluated
    assert codec.encode(first) == {"eligibility_count": lower, "schedule::param_schedule_1": upper}
    assert codec.encode(second) == {
        "eligibility_count": lower + 2,
        "schedule::param_schedule_1": lower + 1,
    }
    assert first["candidate_hash"] != second["candidate_hash"]
    assert codec.encode(context["candidate_template"]) == {
        "eligibility_count": lower,
        "schedule::param_schedule_1": lower,
    }
    if typed_count:
        assert first["trinity_bundle"]["policy_spec"]["interventions"][0]["params"]["count"] == {
            "value": lower,
            "label": "eligible units",
        }
        assert second["parameter_schedule"][0]["scheduled_value"] == {
            "value": lower + 1,
            "label": "eligible units",
        }

    # The local codec preserves the integers. The proposal wire separately
    # enforces its safe JSON range at the coordinator's preflight.
    exact_local = {
        "eligibility_count": 2**53 + 1,
        "schedule::param_schedule_1": 2**53 + 3,
    }
    assert codec.encode(codec.decode(exact_local, template=context["candidate_template"])) == (
        exact_local
    )


@pytest.mark.parametrize("typed_count", [False, True], ids=["integer", "count"])
def test_policy_search_refuses_unsafe_integer_bounds_before_evaluation(typed_count: bool) -> None:
    candidate = _integer_parameter_candidate(2**53 + 1, 2**53 + 4, typed_count)
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(enable_hybrid_seeds=False)
    )
    structure = StructureCandidate(
        structure_id=candidate.candidate_id,
        candidate=candidate,
        candidate_hash=candidate.candidate_hash(),
        policy_family="test_policy",
        source="test",
    )
    with pytest.raises(
        ValueError,
        match="policy_search_integer_bounds_outside_safe_json_range:eligibility_count",
    ):
        coordinator.run_parameter_search(
            structure,
            loop_id="unsafe_integer_space",
            stage_a_evaluator=lambda *_: pytest.fail("unsafe axis reached Stage A"),
            stage_b_evaluator=lambda *_: pytest.fail("unsafe axis reached Stage B"),
        )


def test_phase2_bounds_distinguish_adjacent_large_integers() -> None:
    lower, upper = 2**53 + 1, 2**53 + 4
    accepted = derive_phase2_parameter_bounds(
        workspace_id="ws-exact-integer",
        invocation_id="invoke-exact-integer",
        default=lower,
        lower=lower,
        upper=upper,
    )
    assert accepted.blocker is None
    assert accepted.frontier_payload["bounds"] == {"lower": lower, "upper": upper}
    assert accepted.applicability.checked_preconditions[0]["lower_observed"] == lower

    reversed_bounds = derive_phase2_parameter_bounds(
        workspace_id="ws-exact-integer",
        invocation_id="invoke-reversed-integer",
        default=lower,
        lower=lower,
        upper=lower - 1,
    )
    assert reversed_bounds.blocker is not None
    assert reversed_bounds.applicability.failed_preconditions[0]["reason"] == (
        "lower_bound_exceeds_upper_bound"
    )


def test_phase2_parameter_search_blocks_missing_explicit_bounds() -> None:
    candidate = _candidate()
    parameter = candidate.trinity_bundle.policy_spec.parameters[0].model_copy(
        update={"min_value": None, "max_value": None}
    )
    policy_spec = candidate.trinity_bundle.policy_spec.model_copy(
        update={"parameters": [parameter]}
    )
    candidate = candidate.model_copy(
        update={
            "trinity_bundle": candidate.trinity_bundle.model_copy(
                update={"policy_spec": policy_spec}
            ),
            "parameter_schedule": [],
        }
    )
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(
            enable_hybrid_seeds=False,
            require_explicit_parameter_bounds=True,
        )
    )

    with pytest.raises(ValueError, match="no default zero may be used"):
        coordinator.build_parameter_search_spec(candidate)


def test_default_parameter_search_blocks_missing_bounds_instead_of_inference() -> None:
    candidate = _candidate()
    parameter = candidate.trinity_bundle.policy_spec.parameters[0].model_copy(
        update={"min_value": None, "max_value": None}
    )
    policy_spec = candidate.trinity_bundle.policy_spec.model_copy(
        update={"parameters": [parameter]}
    )
    candidate = candidate.model_copy(
        update={
            "trinity_bundle": candidate.trinity_bundle.model_copy(
                update={"policy_spec": policy_spec}
            ),
            "parameter_schedule": [],
        }
    )
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(enable_hybrid_seeds=False)
    )

    with pytest.raises(ValueError, match="no default zero may be used"):
        coordinator.build_parameter_search_spec(candidate)


def test_legacy_inferred_bounds_require_explicit_shadow_opt_in() -> None:
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(
            enable_hybrid_seeds=False,
            require_explicit_parameter_bounds=False,
        )
    )

    with pytest.raises(ValueError, match="legacy-shadow/candidate-only"):
        coordinator.build_parameter_search_spec(_candidate())


def test_build_optimizer_objective_spec_derives_multi_objective_surface() -> None:
    candidate = _candidate()
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(enable_hybrid_seeds=False)
    )

    spec = coordinator.build_optimizer_objective_spec(candidate)
    template = ObjectiveStack().evaluate(PolicyEvaluationBundle(candidate=candidate))
    expected_names = list(
        dict.fromkeys(
            [
                *template.primary.keys(),
                *template.secondary.keys(),
                *template.penalties.keys(),
            ]
        )
    )

    assert spec.objective_names == expected_names
    assert len(spec.constraint_extractors) == len(template.hard_constraints)
    assert set(spec.frontier_projection_names) == set(
        template.frontier_objectives("global_feasible")
    )


def test_parameter_search_updates_shared_pareto_registry(tmp_path) -> None:
    candidate = _candidate()
    registry = ParetoRegistry(tmp_path / "registry")
    coordinator = HierarchicalSearchCoordinator(
        pareto_registry=registry,
        config=HierarchicalSearchConfig(
            enable_hybrid_seeds=False,
            max_parameter_iterations=3,
            require_explicit_parameter_bounds=False,
            allow_legacy_shadow_inferred_bounds=True,
        ),
    )
    structure = coordinator.generate_structure_candidates(candidate)[0]

    result = coordinator.run_parameter_search(
        structure,
        loop_id="loop_search",
        stage_b_evaluator=lambda candidate_payload, context: {
            "simulation_results": {
                "gdp_change": float(
                    candidate_payload["trinity_bundle"]["policy_spec"]["interventions"][0][
                        "params"
                    ]["rate"]
                )
            },
            "policy_evaluation": _evaluation_vector(structure.candidate).model_dump(mode="json"),
        },
    )

    snapshot = registry.get_snapshot("loop_search")
    assert result.iterations_completed >= 1
    assert snapshot.entries
    assert snapshot.frontiers["global_feasible"]


def test_parameter_search_uses_transfer_warm_start_without_mixing_seed_only_entries(
    tmp_path,
) -> None:
    candidate = _candidate()
    registry = ParetoRegistry(tmp_path / "registry")
    registry.update(
        "loop_source",
        candidate_hash=f"{candidate.candidate_hash()}::seed",
        evaluation=_evaluation_vector(candidate).model_copy(
            update={"candidate_id": "seed_candidate"}
        ),
        candidate_id="seed_candidate",
        policy_family="core_family",
        seed_payload=candidate.model_dump(mode="json"),
        transfer_context=TransferContext(
            task_family="policy",
            domain="fiscal",
            run_id="loop_source",
            tenant_hash="tenant-a",
        ),
    )
    coordinator = HierarchicalSearchCoordinator(
        pareto_registry=registry,
        config=HierarchicalSearchConfig(
            enable_hybrid_seeds=False,
            max_parameter_iterations=2,
            require_explicit_parameter_bounds=False,
            allow_legacy_shadow_inferred_bounds=True,
        ),
    )
    structure = coordinator.generate_structure_candidates(candidate)[0]

    result = coordinator.run_parameter_search(
        structure,
        loop_id="loop_target",
        initial_context={"domain": "labor", "tenant_hash": "tenant-a"},
        stage_b_evaluator=lambda candidate_payload, context: {
            "simulation_results": {"gdp_change": 0.1},
            "policy_evaluation": _evaluation_vector(structure.candidate).model_dump(mode="json"),
        },
    )

    snapshot = registry.get_snapshot("loop_target")
    assert result.telemetry["frontier_seed_count"] >= 1
    assert result.telemetry["cross_domain_seed_count"] >= 1
    assert snapshot.entries
    assert all(entry.seed_only is False for entry in snapshot.entries.values())


def test_parameter_search_does_not_promote_infeasible_candidates_to_feasible_frontier(
    tmp_path,
) -> None:
    candidate = _candidate()
    registry = ParetoRegistry(tmp_path / "registry")
    coordinator = HierarchicalSearchCoordinator(
        pareto_registry=registry,
        config=HierarchicalSearchConfig(
            enable_hybrid_seeds=False,
            max_parameter_iterations=2,
            require_explicit_parameter_bounds=False,
            allow_legacy_shadow_inferred_bounds=True,
        ),
    )
    structure = coordinator.generate_structure_candidates(candidate)[0]

    infeasible_vector = _evaluation_vector(structure.candidate).model_copy(
        update={
            "feasible": False,
            "blocking_reasons": ["budget_cap"],
        }
    )
    result = coordinator.run_parameter_search(
        structure,
        loop_id="loop_infeasible",
        stage_b_evaluator=lambda candidate_payload, context: {
            "simulation_results": {"gdp_change": 0.1},
            "policy_evaluation": infeasible_vector.model_dump(mode="json"),
        },
    )

    snapshot = registry.get_snapshot("loop_infeasible")
    assert result.iterations_completed >= 1
    assert snapshot.entries
    assert snapshot.frontiers["global_feasible"] == []
    assert all(entry.evaluation.feasible is False for entry in snapshot.entries.values())


@pytest.mark.parametrize("gateway_available", [True, False], ids=["available", "absent"])
def test_generate_structure_candidates_marks_hybrid_seeds_as_deterministic(
    monkeypatch,
    gateway_available: bool,
) -> None:
    class GatewayCallSpy:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def generate(self, **kwargs: object) -> None:
            self.calls.append(kwargs)
            raise AssertionError("deterministic hybrid seed generation must not call the gateway")

    client = GatewayCallSpy()
    candidate = _candidate()
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(enable_hybrid_seeds=True, max_hybrid_seeds=2),
    )
    monkeypatch.setattr(
        "polisyos.scientist.policy_design.search.create_traced_gateway_client",
        lambda **kwargs: client if gateway_available else None,
    )

    structures = coordinator.generate_structure_candidates(candidate)
    hybrid = [item for item in structures if item.source == "hybrid_seed_deterministic"]

    assert len(hybrid) == 2
    assert len({item.candidate_hash for item in hybrid}) == len(hybrid)
    assert all(item.metadata["hybrid_gateway_available"] is gateway_available for item in hybrid)
    assert {item.candidate.metadata["hybrid_seed_type"] for item in hybrid} == {
        "transport_surface",
        "evidence_surface",
    }
    assert all(
        item.candidate.transport_assumptions
        for item in hybrid
        if item.candidate.metadata["hybrid_seed_type"] == "transport_surface"
    )
    assert all(
        item.candidate.evidence_assumptions
        for item in hybrid
        if item.candidate.metadata["hybrid_seed_type"] == "evidence_surface"
    )
    assert client.calls == []


def test_narrative_search_does_not_mutate_readiness_or_frontier(tmp_path) -> None:
    candidate = _candidate()
    registry = ParetoRegistry(tmp_path / "registry")
    coordinator = HierarchicalSearchCoordinator(
        pareto_registry=registry,
        config=HierarchicalSearchConfig(enable_hybrid_seeds=False),
    )
    readiness = DecisionReadinessContract(
        readiness_level=DecisionReadiness.RECOMMENDATION_READY,
        required_judges_passed=["structural"],
        required_uncertainty_bounds={},
        mandatory_human_gate=False,
        assumptions_must_be_surfaced=["Elasticity remains stable in the policy horizon."],
        expiry_conditions=["freshness_violation"],
        evidence_depth_required="replicated",
    )
    bundle = TranslatorInputBundle(
        dossier=ChampionPolicyDossier(
            candidate_id=candidate.candidate_id,
            candidate_hash=candidate.candidate_hash(),
            readiness_level=DecisionReadiness.RECOMMENDATION_READY.value,
            executive_summary="Candidate candidate_policy is assessed at recommendation_ready.",
            objective_summary={"policy_value": 1.0},
            constraint_summary=[
                ConstraintSatisfactionEntry(
                    constraint_name="policy_budget_constraint",
                    status="near_binding",
                )
            ],
            subgroup_harms=[],
            surfaced_assumptions=readiness.assumptions_must_be_surfaced,
            uncertainty_summary={"statistical": 0.2},
            transport_summary={},
            governance_summary={},
            stress_summary={},
        ),
        readiness_contract=readiness,
        constraint_report=ConstraintSatisfactionReport(
            candidate_id=candidate.candidate_id,
            feasible=True,
            constraints=[
                ConstraintSatisfactionEntry(
                    constraint_name="policy_budget_constraint",
                    status="near_binding",
                )
            ],
        ),
        subgroup_report=SubgroupImpactReport(candidate_id=candidate.candidate_id),
        uncertainty_report=UncertaintyReport(
            candidate_id=candidate.candidate_id,
            readiness_level=DecisionReadiness.RECOMMENDATION_READY.value,
            uncertainties={"statistical": 0.2},
            binding_types=[],
        ),
    )

    before = registry.get_snapshot("loop_narrative")
    variants = coordinator.run_narrative_search([(candidate.candidate_hash(), bundle)])
    after = registry.get_snapshot("loop_narrative")

    assert variants
    assert bundle.readiness_contract.readiness_level == DecisionReadiness.RECOMMENDATION_READY
    assert before.entries == after.entries
