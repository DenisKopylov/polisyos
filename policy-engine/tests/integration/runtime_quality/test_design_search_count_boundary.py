"""Keep native portfolio hard bounds exact at a repeating population ratio."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from fractions import Fraction
from functools import partial
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import FileSystemCAS, ensure_ir_artifact_store
from polisyos.core.contracts import SelectedArtifactRef
from polisyos.ir.governance import ConstraintSpec
from polisyos.ir.kernel.values import RateValue
from polisyos.ir.trinity import TrinityBundle, persist_trinity_bundle_artifact
from polisyos.runtime.quality.candidate_mechanism_registry import (
    execute_candidate_mechanism_registry,
    read_candidate_mechanism_registry,
)
from polisyos.runtime.quality.design_search_portfolio import (
    DesignSearchMetric,
    DesignSearchProgram,
    DesignSearchRequest,
    _portfolio_inputs,
    _PortfolioRecord,
    _put,
    execute_design_search_portfolio,
    read_design_search_portfolio,
)
from polisyos.runtime.quality.measured_decision_framing import verify_measured_decision_framing
from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline
from polisyos.runtime.quality.world_model_record import (
    WorldModelRecordError,
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.methods.search.measured_decision import ProtectedScenarioMetric
from polisyos.scientist.policy_design import (
    FiniteProgramAxis,
    FiniteProgramBudget,
    MeasuredDecisionRule,
    materialize_measured_decision,
    persist_measured_decision_rule,
    read_measured_decision,
)
from tests._helpers.candidate_mechanism_registry import build_candidate_mechanism_case
from tests._helpers.design_search_portfolio import (
    ACCESS,
    FLOOR,
    DesignSearchCase,
    _arms,
    _compile_program,
    _decision,
    _measurement,
)

if TYPE_CHECKING:
    from pathlib import Path


def _count_boundary_case(root: Path) -> tuple[DesignSearchCase, str]:
    """Build one actual native tax program over a three-person local roster."""
    case = build_candidate_mechanism_case(root, incomes=(8.0, 16.0, 12.0))
    baseline = read_temporal_policy_baseline(
        case.store, case.request.baseline_ref, trust=case.trust
    )
    world = load_world_model_record(case.store, baseline.request.world_ref)
    registry_ref = asyncio.run(
        execute_candidate_mechanism_registry(
            case.store,
            case.request.model_copy(
                update={"grammar_refs": tuple(map(case.persist_grammar, _arms()))}
            ),
            trust=case.trust,
        )
    )
    registry = read_candidate_mechanism_registry(case.store, registry_ref, trust=case.trust)
    candidate_ids = {row.policy.policy_id: row.candidate_id for row in registry.candidates}
    tax_only_id = candidate_ids["tax_only"]

    definitions = {
        metric: _measurement(case.store, metric, baseline.measurement_version)
        for metric in (ACCESS, FLOOR)
    }
    prior_ref = _decision(case, definitions)
    prior = read_measured_decision(
        case.store,
        prior_ref,
        verify_framing=partial(verify_measured_decision_framing, case.store),
    )

    threshold = Decimal("0.6666666666666666666666666666")
    bound = ConstraintSpec(
        constraint_id="resident_floor",
        slot_id=FLOOR,
        operator="<=",
        value=RateValue(value=threshold),
    )
    frame = case.frame.model_copy(update={"hard_constraints": [bound]})
    frame_ref = SelectedArtifactRef.model_validate(
        persist_trinity_bundle_artifact(
            ensure_ir_artifact_store(case.store),
            TrinityBundle(
                problem_frame=frame,
                policy_spec=_arms()[0],
                model_spec=case.model,
            ),
        ).model_dump()
    )
    rule_ref = persist_measured_decision_rule(
        case.store,
        MeasuredDecisionRule(
            case_id=frame.problem_id,
            revision="resident-two-thirds-bound.v1",
            rule_owner="district-access-reviewer",
            source_ref=frame_ref,
            constraints=(bound,),
            measurement_definitions=definitions,
            protected_groups={bound.constraint_id: "resident"},
            scenario_group_metrics={
                bound.constraint_id: ProtectedScenarioMetric(
                    slot_id="agents.income", population_positions=(), threshold=Decimal("10.8")
                )
            },
            scenario_world_refs=(
                SelectedArtifactRef.model_validate(baseline.request.world_ref.model_dump()),
            ),
        ),
    )
    selection = prior.selection.model_copy(update={"frame_ref": frame_ref, "rule_ref": rule_ref})
    decision_ref = materialize_measured_decision(
        case.store,
        selection,
        verify_framing=partial(verify_measured_decision_framing, case.store),
    )

    views = world_model_artifact_views(world)
    binding = world.slot_binding("agents.income")
    assert binding is not None
    metrics = (
        DesignSearchMetric(
            metric_id=ACCESS,
            definition_ref=definitions[ACCESS],
            slot_id="agents.income",
            slot_unit=binding.unit,
            population_ref="resident",
            threshold=10.8,
        ),
        DesignSearchMetric(
            metric_id=FLOOR,
            definition_ref=definitions[FLOOR],
            slot_id="agents.income",
            slot_unit=binding.unit,
            population_ref="resident",
            threshold=10.8,
        ),
    )
    programs = tuple(
        DesignSearchProgram(
            candidate_id=row.candidate_id,
            compile_reports=(
                {"controlled": _compile_program(case, row.policy, views, case.model)}
                if row.candidate_id == tax_only_id
                else {}
            ),
            approximation=100.0 if row.candidate_id == tax_only_id else -100.0,
        )
        for row in registry.candidates
    )
    request = DesignSearchRequest(
        registry_ref=registry_ref,
        world_ref=baseline.request.world_ref,
        decision_ref=decision_ref,
        model_worlds={"controlled": baseline.request.world_ref},
        axes=(FiniteProgramAxis(metric_id=ACCESS, unit="ratio", direction="maximize"),),
        metrics=metrics,
        programs=programs,
        budget=FiniteProgramBudget(joint_trials=1, work_units=1),
        strategy="approximation_first",
    )
    return DesignSearchCase(case.store, request, case.trust, candidate_ids), tax_only_id


def test_native_count_bound_uses_reopened_exact_numerator_and_denominator(
    tmp_path: Path,
) -> None:
    """Reject a rounded float pass when the native roster is exactly two of three."""
    case, tax_only_id = _count_boundary_case(tmp_path)
    result_ref = execute_design_search_portfolio(case.store, case.request, trust=case.trust)
    result = read_design_search_portfolio(case.store, result_ref, trust=case.trust)

    threshold = Decimal("0.6666666666666666666666666666")
    rounded_legacy_measure = Decimal(str(float(Fraction(2, 3))))
    assert rounded_legacy_measure <= threshold
    assert Fraction(2, 3) > Fraction(threshold)
    assert result.run.scheduled == (tax_only_id,)
    assert result.rule_version == "policyos.runtime.design_search_portfolio.v2"
    assert result.measurement_counts[tax_only_id]["controlled"][FLOOR] == (2, 3)
    [bound] = result.checked_constraints[tax_only_id]["controlled"]
    assert (bound.constraint_id, bound.status, bound.reason) == (
        "resident_floor",
        "violated",
        "bound_violated",
    )
    trial = next(row for row in result.trials if row.candidate_id == tax_only_id)
    assert trial.status == "infeasible"
    result.require_current_comparison()
    for key in ("rule_version", "measurement_counts"):
        with pytest.raises(ValidationError, match=key):
            type(result).model_validate_json(result.model_dump_json(exclude={key}))
    missing = result.model_dump(mode="json")
    del missing["measurement_counts"][tax_only_id]["controlled"][FLOOR]
    with pytest.raises(ValidationError, match="design_search_count_observation_mismatch"):
        type(result).model_validate(missing)
    assert tax_only_id not in result.frontier_ids
    assert tax_only_id not in result.value_sets

    # The same exact native snapshots used to permit this arm. Reconstruct
    # the rounded verdict and verify it can be read only under the old rule.
    rounded_trials = tuple(
        row.model_copy(update={"status": "feasible", "reasons": ()})
        if row.candidate_id == tax_only_id
        else row
        for row in result.trials
    )
    false_pass = _PortfolioRecord(
        request=result.request, run=result.run.model_copy(update={"trials": rounded_trials})
    )
    changed_ref = _put(case.store, false_pass, _portfolio_inputs(false_pass))
    with pytest.raises(ValueError, match="design_search_replay_joint_result_changed"):
        read_design_search_portfolio(case.store, changed_ref, trust=case.trust)

    legacy = false_pass.model_copy(
        update={"rule_version": "policyos.runtime.design_search_portfolio.v1"}
    )
    old_ref = _put(case.store, legacy, _portfolio_inputs(legacy))
    old = read_design_search_portfolio(case.store, old_ref, trust=case.trust)
    assert old.rule_version == legacy.rule_version
    assert old.checked_constraints[tax_only_id]["controlled"][0].status == "compliant"
    assert old.frontier_ids == (tax_only_id,)
    with pytest.raises(ValueError, match="design_search_historical_portfolio_requires_reissue"):
        old.require_current_comparison()

    # The selected portfolio stores a reference to the WMR, not a substitute
    # world inside its trial. A fresh reader must retrieve the exact profile.
    world_ref = result.request.model_worlds["controlled"]
    assert world_ref == case.request.model_worlds["controlled"]
    assert world_ref.manifest_profile_sha256 is not None
    source_blob = case.store._paths(world_ref.artifact_id)[0]
    source_bytes = source_blob.read_bytes()
    source_mode = source_blob.stat().st_mode & 0o777
    assert case.store.verify(world_ref).ok
    selected_trials = result.trials
    try:
        source_blob.unlink()
        missing_source_reader = FileSystemCAS(case.store.root)
        assert missing_source_reader.verify(result_ref).ok
        assert not missing_source_reader.verify(world_ref).ok
        with pytest.raises(WorldModelRecordError) as missing_source:
            read_design_search_portfolio(missing_source_reader, result_ref, trust=case.trust)
        assert missing_source.value.code == "world_model_record_integrity_or_lineage_invalid"

        # Keeping the original content-addressed filename cannot make a
        # replacement payload satisfy the persisted manifest and profile.
        source_blob.write_bytes(b"replacement WMR bytes")
        changed_source_reader = FileSystemCAS(case.store.root)
        assert changed_source_reader.verify(result_ref).ok
        assert not changed_source_reader.verify(world_ref).ok
        with pytest.raises(WorldModelRecordError) as changed_source:
            read_design_search_portfolio(changed_source_reader, result_ref, trust=case.trust)
        assert changed_source.value.code == "world_model_record_integrity_or_lineage_invalid"
    finally:
        source_blob.write_bytes(source_bytes)
        source_blob.chmod(source_mode)

    restored_source_reader = FileSystemCAS(case.store.root)
    assert restored_source_reader.verify(world_ref).ok
    restored_result = read_design_search_portfolio(
        restored_source_reader, result_ref, trust=case.trust
    )
    assert restored_result == result
    assert restored_result.trials == selected_trials
