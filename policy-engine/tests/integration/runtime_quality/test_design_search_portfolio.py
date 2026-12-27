"""Verify the selected L07 finite portfolio with independent arithmetic and cold replay."""

from __future__ import annotations

import json
import subprocess
import sys
from decimal import Decimal
from fractions import Fraction
from functools import partial
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import ArtifactRef, PutOptions, input_ref_from_artifact_ref
from polisyos.core.canon import CanonSpec
from polisyos.foundry.execute import admit_execution_source, load_state_snapshot
from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality.candidate_mechanism_registry import (
    read_candidate_mechanism_registry,
)
from polisyos.runtime.quality.design_axes.executed_composition import read_executed_composition
from polisyos.runtime.quality.design_problem import DesignProblemAuthorityError
from polisyos.runtime.quality.design_search_portfolio import (
    DesignSearchRead,
    DesignSearchRequest,
    _compile_input,
    _portfolio_inputs,
    _PortfolioRecord,
    _put,
    _strategy_family,
    execute_design_search_portfolio,
    read_design_search_portfolio,
)
from polisyos.runtime.quality.measured_decision_framing import verify_measured_decision_framing
from polisyos.runtime.quality.world_model_record import load_world_model_record
from polisyos.scientist.policy_design import FiniteProgramBudget, read_measured_decision
from tests._helpers.candidate_mechanism_registry import build_candidate_mechanism_case
from tests._helpers.design_search_portfolio import (
    ACCESS,
    APPROXIMATION,
    BURDEN,
    FLOOR,
    DesignSearchCase,
    build_design_search_case,
)

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.artifacts import FileSystemCAS

pytestmark = pytest.mark.integration


def test_unresolved_population_fact_blocks_before_candidate_registry(tmp_path: Path) -> None:
    """Keep the original unanswered fact as a blocking negative control."""
    with pytest.raises(DesignProblemAuthorityError, match="hard_unknown_unanswered"):
        build_candidate_mechanism_case(tmp_path, unresolved_population_unknown=True)


def _oracle() -> dict[str, tuple[Fraction, Fraction]]:
    initial = Fraction(8)
    after_a = initial * Fraction(9, 8)
    return {
        "tax_only": (initial - Fraction(1000, 1000), Fraction(16)),
        "joint_reversed": (after_a, Fraction(16)),
        "rare_joint": (after_a * Fraction(5, 4), Fraction(16)),
        "broad_subsidy": (initial * Fraction(5, 4), Fraction(20)),
        "small_subsidy": (initial * Fraction(21, 16), Fraction(16)),
        "single_high_subsidy": (initial * Fraction(11, 8), Fraction(16)),
    }


def _independent_frontier(*, minimize_burden: bool) -> tuple[set[str], dict[str, dict[str, float]]]:
    points = {}
    threshold = Fraction(54, 5)
    for label, incomes in _oracle().items():
        points[label] = {
            ACCESS: sum(value >= threshold for value in incomes) / len(incomes),
            BURDEN: float(incomes[0] >= threshold),
            FLOOR: float(incomes[0] >= Fraction(48, 5)),
        }
    valid = {label: row for label, row in points.items() if row[FLOOR] == 1}
    direction = -1 if minimize_burden else 1
    winners = set()
    for label, row in valid.items():
        coords = row[ACCESS], row[BURDEN] * direction
        if not any(
            other[ACCESS] >= coords[0]
            and other[BURDEN] * direction >= coords[1]
            and (other[ACCESS], other[BURDEN] * direction) != coords
            for other in valid.values()
        ):
            winners.add(label)
    return winners, points


def _trial_labels(case: DesignSearchCase, read: DesignSearchRead) -> dict[str, str]:
    labels = {candidate: label for label, candidate in case.ids.items()}
    return {labels[row.candidate_id]: row.status for row in read.trials}


def _cli(case: DesignSearchCase, root: Path, flag: str, path: Path) -> DesignSearchRead:
    trust = root / "local-trust.json"
    trust.write_text(case.trust.model_dump_json(), encoding="utf-8")
    completed = subprocess.run(
        (
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "search-policy-designs",
            "--cas-root",
            str(case.store.root),
            "--trust",
            str(trust),
            flag,
            str(path),
        ),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return DesignSearchRead.model_validate_json(completed.stdout)


def _save_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _reput(
    store: FileSystemCAS,
    ref: ArtifactRef,
    data: dict[str, object],
    *,
    replacement: tuple[str, ArtifactRef] | None = None,
) -> ArtifactRef:
    manifest = store.get_manifest(ref)
    inputs = list(manifest.inputs)
    if replacement is not None:
        role, source = replacement
        inputs = [
            input_ref_from_artifact_ref(source, role=role) if old.role == role else old
            for old in inputs
        ]
    return store.put_json(
        data,
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            inputs=inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def test_native_portfolio_replays_exact_frontier_budget_and_joint_removal(tmp_path: Path) -> None:
    case = build_design_search_case(tmp_path)
    request_path = tmp_path / "request-v32.json"
    reversed_request = case.request.model_copy(
        update={"programs": tuple(reversed(case.request.programs))}
    )
    request_path.write_text(reversed_request.model_dump_json(), encoding="utf-8")
    produced = _cli(case, tmp_path, "--request", request_path)
    locator = tmp_path / "search-ref.json"
    locator.write_text(produced.search_ref.model_dump_json(), encoding="utf-8")
    fresh = _cli(case, tmp_path, "--read", locator)
    assert fresh == produced
    assert fresh.temporal_scope == "single_native_step_only"
    assert "multi_period_effect_or_capacity_feasibility" in fresh.may_not_use_for
    assert tuple(row.candidate_id for row in fresh.trials) == tuple(
        sorted(row.candidate_id for row in fresh.trials)
    )
    expanded_programs = tuple(
        case.request.programs[index % len(case.request.programs)].model_copy(
            update={"candidate_id": f"capacity:{index:04d}"}
        )
        for index in range(513)
    )
    with pytest.raises(ValidationError) as oversized:
        DesignSearchRequest.model_validate(
            {**case.request.model_dump(mode="python"), "programs": expanded_programs}
        )
    assert any(
        error["type"] == "too_long" and error.get("ctx", {}).get("max_length") == 512
        for error in oversized.value.errors()
    )
    _save_json(tmp_path / "retained-search-v32.json", fresh.model_dump(mode="json"))

    winners, points = _independent_frontier(minimize_burden=True)
    assert set(fresh.frontier_ids) == {case.ids[label] for label in winners}
    assert winners == {"rare_joint", "small_subsidy", "single_high_subsidy", "broad_subsidy"}
    assert fresh.coverage == "open_selected_finite_space"
    dispositions = _trial_labels(case, fresh)
    assert dispositions == {
        "tax_only": "infeasible",
        "joint_reversed": "infeasible",
        "not_compiled": "limited",
        **dict.fromkeys(winners, "feasible"),
    }
    by_id = {row.candidate_id: row for row in fresh.trials}
    assert {axis.metric_id for axis in fresh.axes} == {ACCESS, BURDEN}
    rare_id = case.ids["rare_joint"]
    assert set(by_id[rare_id].model_values["controlled"]) == {ACCESS, BURDEN, FLOOR}
    floor_check = fresh.checked_constraints[rare_id]["controlled"]
    assert len(floor_check) == 1
    assert floor_check[0].constraint_id == "resident_floor"
    assert floor_check[0].status == "compliant"
    assert {row.policy_id: row.reason_code for row in fresh.candidate_exclusions} == {
        "unresolved_category": "candidate_operator_or_world_slot_unresolved",
    }
    for label, incomes in _oracle().items():
        candidate = case.ids[label]
        assert by_id[candidate].model_values == {"controlled": points[label]}
        result = admit_execution_source(
            case.store, fresh.native_result_refs[candidate]["controlled"]
        )
        state = load_state_snapshot(
            case.store, snapshot_ref=result.simulation_result.state_snapshot_ref
        )
        assert tuple(state.agents.income.tolist()) == pytest.approx(tuple(map(float, incomes)))
    for label in winners:
        bounds = fresh.value_sets[case.ids[label]]
        assert bounds.lower == bounds.upper == (points[label][ACCESS], points[label][BURDEN])
        assert bounds.representation_status == "search_only"
        assert bounds.data_trust.trust_cap == 0
    assert not set(fresh.frontier_ids) & {case.ids["tax_only"], case.ids["not_compiled"]}

    # A genuine independent native order check. The second call has a zero mask
    # under stale/additive ordering, although both orderings use identical rates.
    rare_id, reversed_id = case.ids["rare_joint"], case.ids["joint_reversed"]
    rare_ref = fresh.composition_refs[rare_id]["controlled"]
    rare = read_executed_composition(case.store, rare_ref)
    reversed_ = read_executed_composition(
        case.store, fresh.composition_refs[reversed_id]["controlled"]
    )
    assert rare.certificate is not None
    assert len(rare.participants) == len(rare.certificate.input_subdesigns) == 2
    assert tuple(row.selected_rows for row in rare.participants) == ((0,), (0,))
    assert tuple(row.selected_rows for row in reversed_.participants) == ((), (0,))
    assert rare.certificate.coupling_gate.verdict == "valid"
    direct = read_executed_composition(
        case.store, fresh.composition_refs[case.ids["broad_subsidy"]]["controlled"]
    )
    assert len(direct.participants) == 1 and direct.certificate is None

    # Compare identical trial, reserved-work and tariff caps on the same registry.
    results = {}
    budget = FiniteProgramBudget(joint_trials=2, work_units=2, protected_trials=1)
    for strategy in ("approximation_first", "coverage_reserved"):
        limited = case.request.model_copy(update={"budget": budget, "strategy": strategy})
        ref = execute_design_search_portfolio(case.store, limited, trust=case.trust)
        results[strategy] = read_design_search_portfolio(case.store, ref, trust=case.trust)
    base, reserved = results["approximation_first"], results["coverage_reserved"]
    assert base.run.cheap_order == reserved.run.cheap_order
    assert base.request.budget == reserved.request.budget
    assert base.actual_work_units == reserved.actual_work_units == 2
    assert base.attempts == reserved.attempts == 2
    assert base.local_compute_charge == reserved.local_compute_charge == Decimal(".050")
    assert base.distinct_mechanisms_executed == reserved.distinct_mechanisms_executed == 2
    assert base.first_useful_candidate_id is None and base.first_useful_ns is None
    assert reserved.first_useful_candidate_id == rare_id and reserved.first_useful_ns is not None
    assert _trial_labels(case, base)["rare_joint"] == "open"
    hidden = next(row for row in base.trials if row.candidate_id == rare_id)
    assert hidden.cheap_score == APPROXIMATION["rare_joint"] and hidden.reasons
    assert rare_id in reserved.frontier_ids
    _save_json(
        tmp_path / "shared-budget-comparison.json",
        {key: result.model_dump(mode="json") for key, result in results.items()},
    )
    _save_json(
        tmp_path / "independent-oracle.json", {"points": points, "frontier": sorted(winners)}
    )

    # Keep all native, score, graph and certificate markers but remove one
    # actual dispatch participant from the owner evidence. The cold reader fails.
    changed = rare.model_dump(mode="json")
    changed["participants"] = changed["participants"][:-1]
    changed_ref = _reput(case.store, rare_ref, changed)
    with pytest.raises(ValueError, match="active_native_participant_denominator_mismatch"):
        read_executed_composition(case.store, changed_ref)

    for patch in ({"unit": "usd"}, {"direction": "minimize"}):
        axes = (case.request.axes[0].model_copy(update=patch), *case.request.axes[1:])
        invalid = case.request.model_copy(update={"axes": axes})
        with pytest.raises(ValueError, match="objective_unit_or_direction_mismatch"):
            execute_design_search_portfolio(case.store, invalid, trust=case.trust)
    with pytest.raises(ValidationError, match="extra_forbidden"):
        DesignSearchRequest.model_validate({**case.request.model_dump(), "weights": {ACCESS: 1}})


def test_small_cas_marks_limited_frontier_and_names_unassessed_programs(
    tmp_path: Path,
) -> None:
    case = build_design_search_case(tmp_path)
    limited_request = case.request.model_copy(
        update={
            "budget": FiniteProgramBudget(joint_trials=1, work_units=1),
            "strategy": "approximation_first",
        }
    )
    assert limited_request.programs == case.request.programs
    limited_ref = execute_design_search_portfolio(case.store, limited_request, trust=case.trust)
    limited = read_design_search_portfolio(case.store, limited_ref, trust=case.trust)

    exact_winners, _ = _independent_frontier(minimize_burden=True)
    assert len(limited.run.scheduled) == 1
    tested_candidate_id = limited.run.scheduled[0]
    tested_label = next(
        label for label, candidate_id in case.ids.items() if candidate_id == tested_candidate_id
    )
    assert tested_label not in exact_winners
    expected_unassessed = tuple(
        sorted(
            candidate_id
            for candidate_id in case.ids.values()
            if candidate_id != tested_candidate_id
        )
    )
    assert limited.frontier_exactness == "observed_subset_only"
    assert limited.frontier_ids == ()
    assert limited.unassessed_candidate_ids == expected_unassessed
    unassessed_winners = {case.ids[label] for label in exact_winners} & set(expected_unassessed)
    assert unassessed_winners == {case.ids[label] for label in exact_winners}
    for row in limited.trials:
        if row.candidate_id in expected_unassessed:
            assert row.status == "open" and row.reasons == ("joint_trial_limit",)
    assert limited.attempts == 1 and limited.actual_work_units == 1

    truncated = limited.model_dump(mode="json")
    truncated["trials"] = truncated["trials"][:-1]
    with pytest.raises(
        ValueError,
        match="design_search_frontier_trial_denominator_mismatch",
    ):
        DesignSearchRead.model_validate(truncated)

    excluded = limited.model_dump(mode="json")
    candidate_id = limited.unassessed_candidate_ids[0]
    for row in excluded["trials"]:
        if row["candidate_id"] == candidate_id:
            row.update(
                {
                    "status": "excluded",
                    "reasons": ["source_exclusion_unverified"],
                    "joint_result_ref": None,
                    "model_values": {},
                    "work_units": 0,
                    "cache_hit": False,
                    "duration_ns": 0,
                    "completed_ns": None,
                }
            )
    excluded["run"]["trials"] = excluded["trials"]
    excluded["frontier_exactness"] = "exact_for_requested_programs"
    excluded["unassessed_candidate_ids"] = []
    with pytest.raises(ValueError, match="design_search_frontier_scope_mismatch"):
        DesignSearchRead.model_validate(excluded)


def test_candidate_action_binding_is_rechecked_for_each_target_world(
    tmp_path: Path,
) -> None:
    case = build_design_search_case(tmp_path, include_rival=True)
    registry = read_candidate_mechanism_registry(
        case.store, case.request.registry_ref, trust=case.trust
    )
    candidate = next(row for row in registry.candidates if row.policy.policy_id == "tax_only")
    program = next(
        row for row in case.request.programs if row.candidate_id == candidate.candidate_id
    )
    decision = read_measured_decision(
        case.store,
        case.request.decision_ref,
        verify_framing=partial(verify_measured_decision_framing, case.store),
    )
    action = candidate.actions[0]

    for model_id, world_ref in case.request.model_worlds.items():
        world = load_world_model_record(case.store, world_ref)
        report_ref = program.compile_reports[model_id]
        assert (
            _compile_input(
                case.store,
                candidate=candidate,
                case_id=decision.case_id,
                report_ref=report_ref,
                world=world,
                seed=case.request.seed,
            )
            is not None
        )

        invalid_actions = (
            (
                action.model_copy(update={"reads_slots": ("agents.income",)}),
                "design_search_candidate_mechanism_io_mismatch",
            ),
            (
                action.model_copy(update={"writes_slots": ("government.balance",)}),
                "design_search_candidate_mechanism_io_mismatch",
            ),
            (
                action.model_copy(update={"target_slot": "agents.reported_income"}),
                "design_search_candidate_target_slot_unresolved",
            ),
            (
                action.model_copy(
                    update={
                        "direct_change": {
                            **action.direct_change,
                            "registered_mechanism": "tax_subsidy",
                        }
                    }
                ),
                "design_search_candidate_mechanism_registration_mismatch",
            ),
        )
        for invalid_action, reason in invalid_actions:
            invalid_candidate = candidate.model_copy(update={"actions": (invalid_action,)})
            with pytest.raises(ValueError, match=reason):
                _compile_input(
                    case.store,
                    candidate=invalid_candidate,
                    case_id=decision.case_id,
                    report_ref=report_ref,
                    world=world,
                    seed=case.request.seed,
                )

    family = _strategy_family(candidate, rule_version=registry.rule_version)
    same_body_other_instrument = action.model_copy(
        update={"direct_change": {**action.direct_change, "selected_instrument": "other label"}}
    )
    assert (
        _strategy_family(
            candidate.model_copy(update={"actions": (same_body_other_instrument,)}),
            rule_version=registry.rule_version,
        )
        == family
    )

    different_registered_mechanism = action.model_copy(
        update={
            "direct_change": {
                **action.direct_change,
                "registered_mechanism": "tax_subsidy",
            }
        }
    )
    assert (
        _strategy_family(
            candidate.model_copy(update={"actions": (different_registered_mechanism,)}),
            rule_version=registry.rule_version,
        )
        != family
    )
    different_parameters = action.model_copy(
        update={
            "direct_change": {
                **action.direct_change,
                "parameters": {**action.direct_change["parameters"], "rate": "0.5"},
            }
        }
    )
    assert (
        _strategy_family(
            candidate.model_copy(update={"actions": (different_parameters,)}),
            rule_version=registry.rule_version,
        )
        != family
    )

    legacy_action = action.model_copy(
        update={
            "direct_change": {
                key: value
                for key, value in action.direct_change.items()
                if key != "selected_instrument"
            }
        }
    )
    legacy_candidate = candidate.model_copy(update={"actions": (legacy_action,)})
    legacy_actions = []
    for legacy_row in legacy_candidate.actions:
        structure = legacy_row.model_dump(mode="json", exclude={"direct_change"})
        structure["mechanism_bindings"] = legacy_row.direct_change.get("mechanism_bindings", [])
        legacy_actions.append(structure)
    assert _strategy_family(
        legacy_candidate, rule_version="n4.bounded_mechanism_identity.v2"
    ) == gy_content_hash(
        {"actions": legacy_actions, "composition": legacy_candidate.policy.composition}
    )


def test_new_framed_direction_changes_the_supported_frontier(tmp_path: Path) -> None:
    case = build_design_search_case(tmp_path, burden_direction="maximize")
    receipt = execute_design_search_portfolio(case.store, case.request, trust=case.trust)
    fresh = read_design_search_portfolio(case.store, receipt, trust=case.trust)
    winners, points = _independent_frontier(minimize_burden=False)
    assert {case.ids[label] for label in winners} == set(fresh.frontier_ids)
    assert winners == {"rare_joint", "single_high_subsidy"}
    assert set(fresh.dominated_by) == {case.ids["broad_subsidy"], case.ids["small_subsidy"]}
    _save_json(tmp_path / "new-direction.json", fresh.model_dump(mode="json"))
    _save_json(
        tmp_path / "new-direction-oracle.json", {"points": points, "frontier": sorted(winners)}
    )


def test_missing_held_world_completion_cannot_promote_partial_point(tmp_path: Path) -> None:
    case = build_design_search_case(tmp_path, burden_direction="maximize", include_rival=True)
    complete_ref = execute_design_search_portfolio(case.store, case.request, trust=case.trust)
    complete = read_design_search_portfolio(case.store, complete_ref, trust=case.trust)
    high = case.ids["single_high_subsidy"]
    rare = case.ids["rare_joint"]
    assert complete.model_ids == ("controlled", "rival")
    assert complete.frontier_ids == (high,)
    full_trials = {row.candidate_id: row for row in complete.trials}
    assert full_trials[rare].model_values["controlled"][FLOOR] == 1
    assert full_trials[rare].model_values["rival"][FLOOR] == 0
    assert full_trials[rare].status == "infeasible"
    assert set(complete.native_result_refs[rare]) == {"controlled", "rival"}

    # Reissue a CAS portfolio record whose request maps the same two model IDs
    # to the other selected worlds and matching compile reports. Its retained
    # trials still carry the original world map and must fail on cold readback.
    retained = _PortfolioRecord(request=complete.request, run=complete.run)
    selected_worlds = retained.request.model_worlds
    reassigned_worlds = {
        "controlled": selected_worlds["rival"],
        "rival": selected_worlds["controlled"],
    }
    reassigned_programs = tuple(
        row.model_copy(
            update={
                "compile_reports": {
                    "controlled": row.compile_reports["rival"],
                    "rival": row.compile_reports["controlled"],
                }
            }
        )
        if set(row.compile_reports) == {"controlled", "rival"}
        else row
        for row in retained.request.programs
    )
    reassigned_request = retained.request.model_copy(
        update={"model_worlds": reassigned_worlds, "programs": reassigned_programs}
    )
    reassigned_record = retained.model_copy(update={"request": reassigned_request})
    reassigned_ref = _put(case.store, reassigned_record, _portfolio_inputs(reassigned_record))
    assert reassigned_ref != complete_ref
    with pytest.raises(ValueError, match=r"^design_search_joint_trial_scope_mismatch$"):
        read_design_search_portfolio(case.store, reassigned_ref, trust=case.trust)

    partial_programs = tuple(
        row.model_copy(
            update={"compile_reports": {"controlled": row.compile_reports["controlled"]}}
        )
        if row.candidate_id == high
        else row
        for row in case.request.programs
    )
    partial_request = case.request.model_copy(update={"programs": partial_programs})
    partial_ref = execute_design_search_portfolio(case.store, partial_request, trust=case.trust)
    partial = read_design_search_portfolio(case.store, partial_ref, trust=case.trust)
    incomplete = next(row for row in partial.trials if row.candidate_id == high)
    assert incomplete.model_values == {"controlled": full_trials[high].model_values["controlled"]}
    assert incomplete.status == "limited"
    assert "rival:compile_missing_or_refused" in incomplete.reasons
    assert high not in partial.frontier_ids and high not in partial.value_sets
    assert set(partial.frontier_ids) == {case.ids["broad_subsidy"], case.ids["small_subsidy"]}
    _save_json(tmp_path / "two-held-worlds.json", complete.model_dump(mode="json"))
    _save_json(tmp_path / "missing-held-completion.json", partial.model_dump(mode="json"))
