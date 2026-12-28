from __future__ import annotations

import json
import pickle
from decimal import Decimal
from typing import Any

import pytest

from polisyos.ir.governance.problem_frame import (
    ProblemFrame,
    ProblemFrameCapacity,
    problem_frame_capacity_scope,
)
from polisyos.ir.kernel.values import MoneyValue
from polisyos.ir.trinity.loaders import load_problem_frame
from polisyos.scientist.methods.search.contracts import (
    SearchIteration,
    SearchResult,
    SearchStatus,
)
from polisyos.scientist.methods.search.objective import (
    BudgetDeficitObjective,
    ObjectiveScoreStatus,
)
from polisyos.scientist.policy_design.schema import (
    BudgetPeriodCapacity,
    FallbackVariant,
    MonitoringSignalSpec,
    PolicyCandidateSchema,
)
from polisyos.scientist.policy_design.search import (
    HierarchicalSearchCapacity,
    HierarchicalSearchConfig,
    HierarchicalSearchCoordinator,
    HierarchicalSearchResult,
    HierarchicalSearchState,
    StructureCandidate,
    _canonicalize_structure_candidates,
    policy_evaluation_basis_fingerprint,
    policy_program_fingerprint,
)

from .test_phase_b_output import _candidate


def test_policy_evaluation_basis_binds_period_capacity_schedule() -> None:
    candidate = _candidate().model_copy(
        update={
            "schema_version": "1.1",
            "period_capacity_schedule": [
                BudgetPeriodCapacity(
                    capacity_id="week_capacity",
                    period_unit="week",
                    period_index=0,
                    amount=MoneyValue(amount=Decimal("20"), currency="USD", nominal_year=2026),
                )
            ],
        }
    )
    changed_capacity = candidate.model_copy(
        update={
            "period_capacity_schedule": [
                candidate.period_capacity_schedule[0].model_copy(
                    update={
                        "amount": MoneyValue(
                            amount=Decimal("10"), currency="USD", nominal_year=2026
                        )
                    }
                )
            ]
        }
    )
    assert policy_program_fingerprint(candidate) == policy_program_fingerprint(changed_capacity)
    assert policy_evaluation_basis_fingerprint(candidate) != policy_evaluation_basis_fingerprint(
        changed_capacity
    )


def test_hierarchical_search_models_resolve_nested_projection_contracts() -> None:
    fixture_unit = "fixture-budget-unit"
    objective = BudgetDeficitObjective(expected_unit=fixture_unit).evaluate(
        {
            "budget_deficit": 0.25,
            "metric_units": {"budget_deficit": fixture_unit},
        }
    )
    assessment = objective.score_assessment
    assert assessment is not None
    assert assessment.status is ObjectiveScoreStatus.AVAILABLE
    assert assessment.value is not None

    iteration = SearchIteration(
        iteration=1,
        candidate={"candidate_id": "candidate-search-annotations"},
        objective_value=assessment.value,
        objective_details=[objective],
        is_promising=True,
        stage_a_passed=True,
        stage_b_result={},
        duration_seconds=0.01,
        score_status=assessment.status,
        score_assessment=assessment,
    )
    search_result = SearchResult(
        search_id="search-with-typed-history",
        status=SearchStatus.STOPPED,
        best_candidate={"candidate_id": "candidate-search-annotations"},
        best_objective=assessment.value,
        iterations_completed=1,
        history=[iteration],
        stopping_reason="test",
        total_duration_seconds=0.01,
        stage_a_evaluations=1,
        stage_b_evaluations=1,
    )

    state = HierarchicalSearchState(parameter_search_results={"candidate": search_result})
    result = HierarchicalSearchResult(state=state)

    assert result.state.parameter_search_results["candidate"] is search_result
    assert result.pareto_projection is None
    HierarchicalSearchResult.model_json_schema()

    wire = result.model_dump(mode="json")
    restored = HierarchicalSearchResult.model_validate(wire)
    restored_search_result = restored.state.parameter_search_results["candidate"]
    restored_iteration = restored_search_result.history[0]
    assert isinstance(restored_iteration, SearchIteration)
    assert restored_iteration.objective_details == [objective]
    assert restored_iteration.score_assessment == assessment
    assert pickle.loads(pickle.dumps(iteration)) == iteration  # noqa: S301
    assert pickle.loads(pickle.dumps(search_result)) == search_result  # noqa: S301


def test_program_identity_is_separate_from_full_candidate_and_world_basis() -> None:
    candidate = _candidate()
    policy = candidate.trinity_bundle.policy_spec.model_copy(update={"policy_id": "policy_renamed"})
    renamed = candidate.model_copy(
        update={
            "candidate_id": "candidate_renamed",
            "trinity_bundle": candidate.trinity_bundle.model_copy(update={"policy_spec": policy}),
        }
    )
    model_spec = candidate.trinity_bundle.model_spec.model_copy(update={"model_id": "model_other"})
    other_world = candidate.model_copy(
        update={
            "trinity_bundle": candidate.trinity_bundle.model_copy(update={"model_spec": model_spec})
        }
    )
    other_target = candidate.model_copy(
        update={
            "target_population": candidate.target_population.model_copy(
                update={"description": "A materially different eligible population."}
            )
        }
    )

    assert candidate.candidate_hash() != renamed.candidate_hash()
    assert policy_program_fingerprint(candidate) == policy_program_fingerprint(renamed)
    assert policy_evaluation_basis_fingerprint(candidate) == policy_evaluation_basis_fingerprint(
        renamed
    )
    assert policy_program_fingerprint(candidate) == policy_program_fingerprint(other_world)
    assert policy_evaluation_basis_fingerprint(candidate) != policy_evaluation_basis_fingerprint(
        other_world
    )
    assert policy_program_fingerprint(candidate) != policy_program_fingerprint(other_target)

    structures = _canonicalize_structure_candidates(
        [
            StructureCandidate(
                structure_id="base",
                candidate=candidate,
                candidate_hash=candidate.candidate_hash(),
                policy_family="family",
                source="test",
            ),
            StructureCandidate(
                structure_id="alias",
                candidate=renamed,
                candidate_hash=renamed.candidate_hash(),
                policy_family="family",
                source="test",
            ),
            StructureCandidate(
                structure_id="other_world",
                candidate=other_world,
                candidate_hash=other_world.candidate_hash(),
                policy_family="family",
                source="test",
            ),
        ],
        max_candidates=3,
    )
    assert len(structures) == 2
    assert structures[0].equivalent_candidate_ids == ("candidate_renamed",)


def _base_structure() -> StructureCandidate:
    return HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(enable_hybrid_seeds=False)
    ).generate_structure_candidates(_candidate())[0]


def test_structure_identity_covers_final_family_in_search_and_hybrids() -> None:
    original = _candidate()
    original.metadata.pop("policy_family")
    initial_hash = original.candidate_hash()
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(enable_hybrid_seeds=True)
    )
    result = coordinator.run(original, loop_id="derived_family")
    structures = result.state.structure_candidates
    assert {"deterministic_base", "hybrid_seed_deterministic"} <= {
        item.source for item in structures
    }
    assert original.candidate_hash() == initial_hash
    assert structures[0].candidate_hash != initial_hash
    restored = HierarchicalSearchState.model_validate_json(result.state.model_dump_json())
    for structure in restored.structure_candidates:
        assert structure.candidate_hash == structure.candidate.candidate_hash()
    hybrid = next(
        item for item in restored.structure_candidates if item.source == "hybrid_seed_deterministic"
    )
    assert hybrid.metadata["parent_structure_hash"] == initial_hash
    hybrid.metadata["parent_structure_hash"] = "sha256:" + "f" * 64
    with pytest.raises(ValueError, match="structure_candidate_parent_mismatch"):
        restored.verify_structure_bindings()
    with pytest.raises(ValueError, match="structure_candidate_parent_mismatch"):
        HierarchicalSearchState.model_validate_json(restored.model_dump_json())


def test_structure_budget_keeps_deferred_candidate_in_reopened_search_state() -> None:
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(max_structure_candidates=1, enable_hybrid_seeds=True)
    )
    selection = coordinator.generate_structure_candidates(_candidate())
    assert len(selection) == 1
    assert selection.deferred
    assert all(item.assessment == "not_assessed" for item in selection.deferred)
    assert all(item.reason == "structure_budget_exceeded" for item in selection.deferred)
    result = coordinator.run(_candidate(), loop_id="bounded_structure_search")
    restored = HierarchicalSearchState.model_validate_json(result.state.model_dump_json())
    assert restored.structure_coverage == "open_candidate_space"
    assert restored.narrative_scope == "not_requested"
    assert [item.candidate.candidate_hash for item in restored.deferred_structure_candidates] == [
        item.candidate.candidate_hash for item in selection.deferred
    ]
    assert restored.pending_parameter_structure_ids == [
        item.structure_id for item in restored.structure_candidates if item.accepted
    ]
    restored.deferred_structure_candidates[0].candidate.candidate.implementation_notes.append(
        "unbound mutation"
    )
    with pytest.raises(ValueError, match="structure_candidate_content_hash_mismatch"):
        restored.verify_structure_bindings()


def test_structure_search_capacity_requires_explicit_owner_profile_and_replays() -> None:
    from polisyos.scientist.nodes.builtins.planning.run_hierarchical_policy_search import (
        _journal_search_result,
    )

    with pytest.raises(ValueError, match="selected search capacity"):
        HierarchicalSearchConfig(max_structure_candidates=65)
    capacity = HierarchicalSearchCapacity(
        profile_id="large_local", version="2", max_structure_candidates=65
    )
    config = HierarchicalSearchConfig.model_validate(
        {"max_structure_candidates": 65},
        context={"hierarchical_search_capacity": capacity},
    )
    with pytest.raises(ValueError, match="selected search capacity"):
        HierarchicalSearchCoordinator(config=config)
    coordinator = HierarchicalSearchCoordinator(config=config, search_capacity=capacity)
    result = coordinator.run(_candidate(), loop_id="selected_capacity")
    restored = HierarchicalSearchState.model_validate_json(result.state.model_dump_json())
    assert restored.selected_search_capacity == capacity
    assert restored.applied_search_config is not None
    assert restored.applied_search_config["max_structure_candidates"] == 65
    assert restored.structure_coverage == "open_candidate_space"
    restored.verify_structure_bindings(search_capacity=capacity)
    assert (
        _journal_search_result(result, search_capacity=capacity)["state"][
            "selected_search_capacity"
        ]["profile_id"]
        == "large_local"
    )
    corrupt = result.model_copy(deep=True)
    assert corrupt.state.applied_search_config is not None
    corrupt.state.applied_search_config["max_structure_candidates"] = 66
    with pytest.raises(ValueError, match="selected search capacity"):
        _journal_search_result(corrupt, search_capacity=capacity)
    within_profile = result.model_copy(deep=True)
    assert within_profile.state.applied_search_config is not None
    within_profile.state.applied_search_config["max_structure_candidates"] = 64
    with pytest.raises(ValueError, match="config mismatch"):
        _journal_search_result(within_profile, search_capacity=capacity, search_config=config)
    missing = result.model_copy(deep=True)
    missing.state.selected_search_capacity = None
    with pytest.raises(ValueError, match="record is incomplete"):
        _journal_search_result(missing, search_capacity=capacity)
    alternate = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(max_structure_candidates=64), search_capacity=capacity
    ).run(_candidate(), loop_id="alternate_selected_capacity")
    assert alternate.state.selected_search_capacity == restored.selected_search_capacity
    assert alternate.state.applied_search_config != restored.applied_search_config
    legacy = result.state.model_dump(mode="python")
    legacy.pop("selected_search_capacity")
    legacy.pop("selected_problem_frame_capacity")
    legacy.pop("applied_search_config")
    legacy.pop("schema_version")
    assert HierarchicalSearchState.model_validate(legacy).selected_search_capacity is None
    smaller = capacity.model_copy(update={"max_structure_candidates": 64})
    with pytest.raises(ValueError, match="selected search capacity"):
        HierarchicalSearchCoordinator(config=config, search_capacity=smaller)
    with pytest.raises(TypeError, match="selected HierarchicalSearchCapacity"):
        HierarchicalSearchCoordinator(search_capacity=capacity.model_dump())  # type: ignore[arg-type]


def test_structure_search_uses_explicit_frame_capacity_for_fallback_readback() -> None:
    original = _candidate()
    profile = ProblemFrameCapacity(profile_id="large_frame", version="1", max_objectives=21)
    data = original.trinity_bundle.problem_frame.model_dump(mode="python")
    objective = data["objectives"][0]
    data["objectives"] = [objective] + [
        {**objective, "objective_id": f"extra_{index}"} for index in range(20)
    ]
    data.update(schema_version="1.1", capacity_profile=profile.model_dump(mode="python"))
    frame = ProblemFrame.model_validate(data, context={"problem_frame_capacity": profile})
    bundle = original.trinity_bundle.model_copy(update={"problem_frame": frame})
    candidate = original.model_copy(
        update={
            "trinity_bundle": bundle,
            "fallback_variants": [FallbackVariant(variant_id="fallback", trinity_bundle=bundle)],
        }
    )
    with pytest.raises(ValueError, match="capacity"):
        HierarchicalSearchCoordinator().generate_structure_candidates(candidate)
    frame_json = json.dumps(frame.model_dump(mode="json"))
    with pytest.raises(ValueError, match="capacity"):
        load_problem_frame(frame_json, target_schema_version="1.1")

    def verify_nested_default(_: PolicyCandidateSchema) -> bool:
        with pytest.raises(ValueError, match="capacity"):
            HierarchicalSearchCoordinator().generate_structure_candidates(candidate)
        return len(load_problem_frame(frame_json, target_schema_version="1.1").objectives) == 21

    coordinator = HierarchicalSearchCoordinator(
        problem_frame_capacity=profile,
        config=HierarchicalSearchConfig(enable_hybrid_seeds=False),
    )
    selected = coordinator.generate_structure_candidates(
        candidate, structure_validator=verify_nested_default
    )
    assert selected and all(
        len(item.candidate.trinity_bundle.problem_frame.objectives) == 21 for item in selected
    )
    with pytest.raises(ValueError, match="capacity"):
        load_problem_frame(frame_json, target_schema_version="1.1")
    with pytest.raises(TypeError, match="trusted ProblemFrameCapacity"):
        HierarchicalSearchCoordinator(problem_frame_capacity=profile.model_dump())  # type: ignore[arg-type]


def test_default_search_capacity_narrows_to_parent_frame() -> None:
    narrow = ProblemFrameCapacity(profile_id="narrow", version="1", max_objectives=1)
    with problem_frame_capacity_scope(narrow):
        result = HierarchicalSearchCoordinator().run(_candidate(), loop_id="narrow_frame")
        assert result.state.selected_problem_frame_capacity is not None
        assert result.state.selected_problem_frame_capacity.max_objectives == 1


def test_monitoring_hybrid_selects_uncovered_metric_after_covered_one() -> None:
    candidate = _candidate()
    frame = candidate.trinity_bundle.problem_frame
    first = frame.objectives[0]
    second = first.model_copy(update={"objective_id": "another", "metric_id": "second_metric"})
    bundle = candidate.trinity_bundle.model_copy(
        update={"problem_frame": frame.model_copy(update={"objectives": [first, second]})}
    )
    candidate = candidate.model_copy(
        update={
            "trinity_bundle": bundle,
            "monitoring_plan": [
                MonitoringSignalSpec(monitoring_id="known", metric_id=first.metric_id)
            ],
        }
    )
    seed = HierarchicalSearchCoordinator()._build_monitoring_hybrid_seed(candidate)
    assert seed is not None
    assert seed.monitoring_plan[-1].metric_id == "second_metric"


def test_structure_identity_rejects_stale_wire_and_mutated_validator_input() -> None:
    structure = _base_structure()
    payload = structure.model_dump(mode="json")
    payload["candidate"]["implementation_notes"] = ["An unverified replacement"]
    with pytest.raises(ValueError, match="structure_candidate_content_hash_mismatch"):
        StructureCandidate.model_validate(payload)

    def change_subject(candidate: PolicyCandidateSchema) -> bool:
        candidate.metadata["changed_after_critique"] = True
        return True

    with pytest.raises(ValueError, match="structure_candidate_content_hash_mismatch"):
        HierarchicalSearchCoordinator(
            config=HierarchicalSearchConfig(enable_hybrid_seeds=False)
        ).run(_candidate(), loop_id="changed", structure_validator=change_subject)


@pytest.mark.parametrize(
    ("field", "reason"),
    [
        ("candidate_hash", "content_hash_mismatch"),
        ("program_fingerprint", "program_fingerprint_mismatch"),
        ("evaluation_basis_fingerprint", "evaluation_basis_fingerprint_mismatch"),
    ],
)
def test_structure_identity_checked_before_grouping_and_parameter_search(
    field: str, reason: str
) -> None:
    original = _base_structure()
    stale = original.model_copy(update={field: "sha256:" + "0" * 64})
    with pytest.raises(ValueError, match=reason):
        _canonicalize_structure_candidates([original, stale], max_candidates=1)
    with pytest.raises(ValueError, match=reason):
        HierarchicalSearchCoordinator().run_parameter_search(
            stale,
            loop_id="tampered_structure",
            stage_a_evaluator=lambda *_: pytest.fail("invalid candidate reached Stage A"),
            stage_b_evaluator=lambda *_: pytest.fail("invalid candidate reached Stage B"),
        )


def test_structure_identity_prevents_overwriting_another_search_result() -> None:
    original = _base_structure()
    changed = original.candidate.model_copy(update={"implementation_notes": ["revised"]})
    revised = StructureCandidate(
        structure_id=original.structure_id,
        candidate=changed,
        candidate_hash=changed.candidate_hash(),
        source=original.source,
        policy_family=original.policy_family,
    )
    assert original.candidate_hash != revised.candidate_hash
    assert HierarchicalSearchState(structure_candidates=[revised]).structure_candidates == [revised]
    with pytest.raises(ValueError, match="structure_candidate_id_conflict"):
        _canonicalize_structure_candidates([original, revised], max_candidates=1)
    with pytest.raises(ValueError, match="structure_candidate_id_conflict"):
        HierarchicalSearchState(structure_candidates=[original, revised])


def test_rejected_structure_cannot_spend_parameter_budget_or_absorb_an_accepted_alias() -> None:
    accepted = _base_structure()
    assert accepted.accepted
    rejected = accepted.model_copy(
        update={"structure_id": "refused", "accepted": False, "rejection_reason": "no_access"}
    )
    with pytest.raises(ValueError, match="structure_candidate_conflicting_admission"):
        StructureCandidate.model_validate({**accepted.model_dump(), "rejection_reason": "denied"})
    for items in ([accepted, rejected], [rejected, accepted]):
        assert _canonicalize_structure_candidates(items, max_candidates=2) == items
        assert _canonicalize_structure_candidates(items, max_candidates=1) == [accepted]
    with pytest.raises(ValueError, match="structure_candidate_rejected"):
        HierarchicalSearchCoordinator().run_parameter_search(
            rejected,
            loop_id="rejected_structure",
            stage_a_evaluator=lambda *_: pytest.fail("rejected candidate reached Stage A"),
            stage_b_evaluator=lambda *_: pytest.fail("rejected candidate reached Stage B"),
        )


def test_search_context_identifies_the_evaluated_proposal_and_its_parent() -> None:
    structure = _base_structure()
    coordinator = HierarchicalSearchCoordinator(
        config=HierarchicalSearchConfig(
            max_parameter_iterations=2,
            require_explicit_parameter_bounds=False,
            allow_legacy_shadow_inferred_bounds=True,
        )
    )
    calls: list[str] = []
    initial = {
        "candidate_id": "original",
        "candidate_hash": "previous",
        "policy_search_context": {"structure_id": "old", "candidate_hash": "previous"},
    }

    def check(payload: dict[str, Any], context: dict[str, Any]) -> None:
        nested = context["policy_search_context"]
        assert context["candidate_id"] == payload["candidate_id"]
        assert nested["structure_id"] == structure.structure_id
        assert nested["structure_candidate_hash"] == structure.candidate_hash
        assert nested["candidate_hash"] == context["candidate_hash"] == payload["candidate_hash"]
        assert context["candidate_template"] == structure.candidate.as_search_payload()
        calls.append(payload["candidate_hash"])

    def screen(payload: dict[str, Any], context: dict[str, Any]) -> tuple[float, bool]:
        check(payload, context)
        context["policy_search_context"]["candidate_hash"] = "corrupted_between_stages"
        return 0.0, True

    def evaluate(payload: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        check(payload, context)
        return {"candidate_hash": context["candidate_hash"]}

    coordinator.run_parameter_search(
        structure,
        loop_id="context_binding",
        initial_context=initial,
        stage_a_evaluator=screen,
        stage_b_evaluator=evaluate,
    )
    assert len(calls) == 4
    assert calls[::2] == calls[1::2]
    assert any(value != structure.candidate_hash for value in calls)
    assert initial["policy_search_context"] == {"structure_id": "old", "candidate_hash": "previous"}
