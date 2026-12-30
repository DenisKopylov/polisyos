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

from polisyos.core.artifacts import (
    ArtifactRef,
    PutOptions,
    SchemaInfo,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.compiler import CompileReport
from polisyos.core.contracts import CompileRequest
from polisyos.foundry.compile.api import compile as compile_foundry
from polisyos.foundry.execute import admit_execution_source, load_state_snapshot
from polisyos.ir.governance import ConstraintSpec
from polisyos.ir.trinity import load_trinity_bundle_artifact, persist_trinity_bundle_artifact
from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality.candidate_mechanism_registry import (
    read_candidate_mechanism_registry,
)
from polisyos.runtime.quality.design_axes.executed_composition import (
    composition_evidence_reading,
    read_executed_composition,
)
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
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)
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
    assert fresh.rule_version == "policyos.runtime.design_search_portfolio.v2"
    assert fresh.measurement_counts
    legacy_record = _PortfolioRecord(
        request=fresh.request,
        run=fresh.run,
        rule_version="policyos.runtime.design_search_portfolio.v1",
    )
    legacy_ref = _put(case.store, legacy_record, _portfolio_inputs(legacy_record))
    legacy = read_design_search_portfolio(case.store, legacy_ref, trust=case.trust)
    assert legacy.rule_version == legacy_record.rule_version
    assert legacy.measurement_counts == {}
    assert legacy.frontier_ids == fresh.frontier_ids
    # Even when exact and rounded decisions agree, changing only the version
    # on the original bytes must not select a different replay algorithm.
    mixed = _reput(case.store, fresh.search_ref, legacy_record.model_dump(mode="json"))
    with pytest.raises(ValueError, match="design_search_portfolio_rule_schema_mismatch"):
        read_design_search_portfolio(case.store, mixed, trust=case.trust)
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
        assert fresh.measurement_counts[candidate]["controlled"] == {
            ACCESS: (sum(income >= Fraction(108, 10) for income in incomes), len(incomes)),
            BURDEN: (int(incomes[0] >= Fraction(108, 10)), 1),
            FLOOR: (int(incomes[0] >= Fraction(96, 10)), 1),
        }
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


def test_feasible_native_pair_stays_candidate_on_cold_portfolio_export(tmp_path: Path) -> None:
    """Keep the native numerical result visible while composition authority is withheld."""
    case = build_design_search_case(tmp_path)
    pair_id = case.ids["rare_joint"]
    request = case.request.model_copy(
        update={
            "budget": FiniteProgramBudget(joint_trials=1, work_units=1, protected_trials=1),
            "strategy": "coverage_reserved",
        }
    )
    search_ref = execute_design_search_portfolio(case.store, request, trust=case.trust)
    direct = read_design_search_portfolio(case.store, search_ref, trust=case.trust)
    assert direct.run.scheduled == (pair_id,)
    assert direct.actual_work_units == 1

    locator = tmp_path / "native-pair-ref.json"
    locator.write_text(search_ref.model_dump_json(), encoding="utf-8")
    fresh = _cli(case, tmp_path, "--read", locator)
    assert fresh == direct
    trial = next(row for row in fresh.trials if row.candidate_id == pair_id)
    _, expected_points = _independent_frontier(minimize_burden=True)
    assert trial.status == "feasible"
    assert trial.model_values == {"controlled": expected_points["rare_joint"]}
    assert fresh.frontier_ids == (pair_id,)
    assert fresh.authority_purpose == "candidate_portfolio_comparison"
    assert "publication_authority" in fresh.may_not_use_for

    evidence = fresh.composition_evidence[pair_id]["controlled"]
    assert evidence.structural_gate == "valid"
    assert evidence.interaction_coverage == "not_established"
    assert evidence.certificate_verdict == "not_composable"
    assert evidence.unresolved_obligation_codes == (
        "emergent_grounding_missing",
        "provided_authority_missing",
    )
    composition = read_executed_composition(
        case.store, fresh.composition_refs[pair_id]["controlled"]
    )
    assert tuple(row.selected_rows for row in composition.participants) == ((0,), (0,))
    assert composition.certificate is not None
    assert composition.certificate.verdict == evidence.certificate_verdict
    assert not composition.certificate.authority_flow
    assert {row.obligation_type for row in composition.certificate.unresolved_obligations} == set(
        evidence.unresolved_obligation_codes
    )
    assert composition_evidence_reading(composition).model_dump(mode="json") == evidence.model_dump(
        mode="json", exclude={"unresolved_obligation_codes"}
    )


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
    tested_trial = next(row for row in limited.trials if row.candidate_id == tested_candidate_id)
    _, exact_points = _independent_frontier(minimize_burden=True)
    assert exact_points[tested_label][FLOOR] == 0
    assert tested_trial.status == "infeasible"
    assert tested_trial.model_values == {"controlled": exact_points[tested_label]}
    assert set(limited.native_result_refs[tested_candidate_id]) == {"controlled"}
    assert any(
        verdict.status == "violated"
        for verdict in limited.checked_constraints[tested_candidate_id]["controlled"]
    )
    expected_unassessed = tuple(
        sorted(
            candidate_id
            for candidate_id in case.ids.values()
            if candidate_id != tested_candidate_id
        )
    )
    assert limited.frontier_exactness == "observed_subset_only"
    assert limited.coverage == "open_selected_finite_space"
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


def test_periodic_candidate_stays_limited_without_a_multi_period_effect_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A calendar action cannot inherit the outcome from the step-zero execution."""
    from polisyos.ir.governance.schedule import ScheduleSpec
    from tests._helpers import design_search_portfolio as fixture

    original_arms = fixture._arms

    def periodic_arms():
        rows = []
        for policy in original_arms():
            if policy.policy_id != "small_subsidy":
                rows.append(policy)
                continue
            (action,) = policy.interventions
            rows.append(
                policy.model_copy(
                    update={
                        "interventions": (
                            action.model_copy(
                                update={"schedule": ScheduleSpec(start_step=1, duration_steps=1)}
                            ),
                        )
                    }
                )
            )
        return tuple(rows)

    monkeypatch.setattr(fixture, "_arms", periodic_arms)
    case = fixture.build_design_search_case(tmp_path)
    candidate_id = case.ids["small_subsidy"]
    ref = execute_design_search_portfolio(case.store, case.request, trust=case.trust)
    read = read_design_search_portfolio(case.store, ref, trust=case.trust)
    trial = next(row for row in read.trials if row.candidate_id == candidate_id)

    assert read.temporal_scope == "single_native_step_only"
    assert trial.status == "limited"
    assert trial.model_values == {}
    assert trial.reasons == ("controlled:temporal_horizon_unsupported",)
    assert candidate_id in read.unassessed_candidate_ids
    assert read.native_result_refs[candidate_id] == {}
    assert candidate_id not in read.frontier_ids


def test_unlowered_governance_constraint_remains_limited_after_fresh_read(
    tmp_path: Path,
) -> None:
    case = build_design_search_case(tmp_path)
    candidate_id = case.ids["single_high_subsidy"]
    selected = read_candidate_mechanism_registry(
        case.store, case.request.registry_ref, trust=case.trust
    )
    candidate = next(row for row in selected.candidates if row.candidate_id == candidate_id)
    target_program = next(row for row in case.request.programs if row.candidate_id == candidate_id)
    compile_ref = target_program.compile_reports["controlled"]
    original_report = CompileReport.model_validate(load_core_json_artifact(case.store, compile_ref))
    assert original_report.ok and original_report.policy_ref is not None

    original_bundle = load_trinity_bundle_artifact(
        ensure_ir_artifact_store(case.store), original_report.policy_ref
    )
    assert original_bundle.policy_spec == candidate.policy
    unlowered_id = "wartime_budget_feasibility"
    updated_frame = original_bundle.problem_frame.model_copy(
        update={
            "soft_constraints": [
                ConstraintSpec(
                    constraint_id=unlowered_id,
                    constraint_type="soft",
                    value="review_required",
                    penalty_weight=Decimal("1"),
                )
            ]
        }
    )
    unlowered_bundle = original_bundle.model_copy(update={"problem_frame": updated_frame})
    unlowered_policy_ref = persist_trinity_bundle_artifact(
        ensure_ir_artifact_store(case.store), unlowered_bundle
    )
    world = load_world_model_record(case.store, case.request.world_ref)
    views = world_model_artifact_views(world)
    compiled = compile_foundry(
        case.store,
        CompileRequest(
            input_kind="trinity",
            policy_ref=ArtifactRef.model_validate(unlowered_policy_ref.model_dump()),
            registry_bundle_ref=views.registry_bundle_ref,
            return_selected_profile=True,
        ),
    )
    assert compiled.ok and compiled.compile_report_ref is not None
    noted_report = CompileReport.model_validate(
        load_core_json_artifact(case.store, compiled.compile_report_ref)
    )
    assert (
        f"governance_constraint_not_lowered:{unlowered_id}" in noted_report.semantic_closure_notes
    )

    budget = FiniteProgramBudget(joint_trials=1, work_units=1)

    def _request(compile_report: ArtifactRef) -> DesignSearchRequest:
        programs = tuple(
            row.model_copy(
                update={
                    "compile_reports": {
                        **row.compile_reports,
                        "controlled": compile_report,
                    },
                    "approximation": 1000.0,
                }
            )
            if row.candidate_id == candidate_id
            else row
            for row in case.request.programs
        )
        return case.request.model_copy(
            update={
                "programs": programs,
                "budget": budget,
                "strategy": "approximation_first",
            }
        )

    noted_ref = execute_design_search_portfolio(
        case.store, _request(compiled.compile_report_ref), trust=case.trust
    )
    noted = read_design_search_portfolio(case.store, noted_ref, trust=case.trust)
    noted_trial = next(row for row in noted.trials if row.candidate_id == candidate_id)
    assert noted_trial.status == "limited"
    assert f"controlled:governance_constraint_not_lowered:{unlowered_id}" in noted_trial.reasons
    assert noted.semantic_limitations == {candidate_id: {"controlled": (unlowered_id,)}}
    assert candidate_id in noted.unassessed_candidate_ids
    assert candidate_id not in noted.frontier_ids and candidate_id not in noted.value_sets
    assert noted.coverage == "open_selected_finite_space"

    clean_ref = execute_design_search_portfolio(case.store, _request(compile_ref), trust=case.trust)
    clean = read_design_search_portfolio(case.store, clean_ref, trust=case.trust)
    clean_trial = next(row for row in clean.trials if row.candidate_id == candidate_id)
    assert clean_trial.status == "feasible"
    assert clean.semantic_limitations == {}
    assert candidate_id in clean.frontier_ids

    current_trial_ref = noted_trial.joint_result_ref
    assert current_trial_ref is not None
    current_manifest = case.store.get_manifest(current_trial_ref)
    legacy_payload = load_core_json_artifact(case.store, current_trial_ref)
    assert isinstance(legacy_payload, dict)
    for attempt in legacy_payload["attempts"]:
        assert isinstance(attempt, dict)
        attempt.pop("semantic_limitations")
    legacy_trial_ref = case.store.put_json(
        legacy_payload,
        PutOptions(
            kind=current_manifest.kind,
            media_type=current_manifest.media_type,
            schema=current_manifest.artifact_schema.model_copy(update={"version": "1.1"}),
            producer=current_manifest.producer,
            inputs=current_manifest.inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    legacy_trials = tuple(
        row.model_copy(update={"joint_result_ref": legacy_trial_ref})
        if row.candidate_id == candidate_id
        else row
        for row in noted.run.trials
    )
    legacy_record = _PortfolioRecord(
        request=noted.request,
        run=noted.run.model_copy(update={"trials": legacy_trials}),
    )
    legacy_search_ref = _put(case.store, legacy_record, _portfolio_inputs(legacy_record))
    with pytest.raises(
        ValueError,
        match="design_search_joint_trial_semantic_limitations_mismatch",
    ):
        read_design_search_portfolio(case.store, legacy_search_ref, trust=case.trust)

    foreign_candidate_id = case.ids["tax_only"]
    foreign_program = next(
        row for row in case.request.programs if row.candidate_id == foreign_candidate_id
    )
    foreign_compile_ref = foreign_program.compile_reports["controlled"]
    foreign_compile_report = CompileReport.model_validate(
        load_core_json_artifact(case.store, foreign_compile_ref)
    )
    assert foreign_compile_report.policy_ref is not None
    assert foreign_compile_report.registry_bundle_ref is not None
    assert original_report.policy_ref != foreign_compile_report.policy_ref
    foreign_manifest = case.store.get_manifest(foreign_compile_ref)
    foreign_failure = CompileReport(
        ok=False,
        policy_ref=foreign_compile_report.policy_ref,
        registry_bundle_ref=foreign_compile_report.registry_bundle_ref,
        semantic_closure_notes=[f"governance_constraint_not_lowered:{unlowered_id}"],
    )
    foreign_failure_ref = case.store.put_json(
        foreign_failure.model_dump(mode="json"),
        PutOptions(
            kind=foreign_manifest.kind,
            media_type=foreign_manifest.media_type,
            schema=SchemaInfo(
                name="polisyos.core.CompileReport", version=foreign_failure.schema_version
            ),
            producer=foreign_manifest.producer,
            inputs=[
                input_ref_from_artifact_ref(foreign_compile_report.policy_ref, role="ir"),
                input_ref_from_artifact_ref(
                    foreign_compile_report.registry_bundle_ref, role="registry_bundle"
                ),
            ],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    unbound_ref = execute_design_search_portfolio(
        case.store, _request(foreign_failure_ref), trust=case.trust
    )
    unbound = read_design_search_portfolio(case.store, unbound_ref, trust=case.trust)
    unbound_trial = next(row for row in unbound.trials if row.candidate_id == candidate_id)
    assert unbound_trial.status == "limited"
    assert "controlled:compile_missing_or_refused" in unbound_trial.reasons
    assert not any(
        "governance_constraint_not_lowered:" in reason for reason in unbound_trial.reasons
    )
    assert unbound.semantic_limitations == {}
    assert candidate_id in unbound.unassessed_candidate_ids
    assert unbound.coverage == "open_selected_finite_space"

    mismatched_edge_failure = foreign_failure.model_copy(
        update={"policy_ref": original_report.policy_ref}
    )
    mismatched_edge_ref = case.store.put_json(
        mismatched_edge_failure.model_dump(mode="json"),
        PutOptions(
            kind=foreign_manifest.kind,
            media_type=foreign_manifest.media_type,
            schema=SchemaInfo(
                name="polisyos.core.CompileReport",
                version=mismatched_edge_failure.schema_version,
            ),
            producer=foreign_manifest.producer,
            inputs=[
                input_ref_from_artifact_ref(foreign_compile_report.policy_ref, role="ir"),
                input_ref_from_artifact_ref(
                    foreign_compile_report.registry_bundle_ref, role="registry_bundle"
                ),
            ],
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    prepared_without_bound_edges = _compile_input(
        case.store,
        candidate=candidate,
        case_id=original_bundle.problem_frame.problem_id,
        report_ref=mismatched_edge_ref,
        world=world,
        seed=case.request.seed,
    )
    assert prepared_without_bound_edges is not None
    assert prepared_without_bound_edges.request is None
    assert prepared_without_bound_edges.semantic_limitations == ()
    # Same failed report with the selected candidate, exact edges and an actual
    # declared constraint. A blanket removal of all failure notes must fail.
    assert noted_report.policy_ref is not None
    assert noted_report.registry_bundle_ref is not None
    for marker, expected in ((unlowered_id, (unlowered_id,)), ("other_scope", ())):
        scoped = CompileReport(
            ok=False,
            policy_ref=noted_report.policy_ref,
            registry_bundle_ref=noted_report.registry_bundle_ref,
            semantic_closure_notes=[f"governance_constraint_not_lowered:{marker}"],
        )
        scoped_ref = case.store.put_json(
            scoped.model_dump(mode="json"),
            PutOptions(
                kind=foreign_manifest.kind,
                media_type=foreign_manifest.media_type,
                schema=SchemaInfo(
                    name="polisyos.core.CompileReport", version=scoped.schema_version
                ),
                producer=foreign_manifest.producer,
                inputs=[
                    input_ref_from_artifact_ref(noted_report.policy_ref, role="ir"),
                    input_ref_from_artifact_ref(
                        noted_report.registry_bundle_ref, role="registry_bundle"
                    ),
                ],
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        prepared = _compile_input(
            case.store,
            candidate=candidate,
            case_id=original_bundle.problem_frame.problem_id,
            report_ref=scoped_ref,
            world=world,
            seed=case.request.seed,
        )
        assert prepared is not None and prepared.request is None
        assert prepared.semantic_limitations == expected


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

    reduced = case.request.model_copy(
        update={
            "model_worlds": {"controlled": case.request.model_worlds["controlled"]},
            "programs": tuple(
                row.model_copy(
                    update={
                        "compile_reports": {
                            key: value
                            for key, value in row.compile_reports.items()
                            if key == "controlled"
                        }
                    }
                )
                for row in case.request.programs
            ),
        }
    )
    with pytest.raises(ValueError, match="design_search_protected_group_world_mismatch"):
        execute_design_search_portfolio(case.store, reduced, trust=case.trust)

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
