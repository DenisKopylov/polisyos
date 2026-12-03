"""Reopen real Foundry and N5 trials under a finite correlated shock law."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    PutOptions,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.ir.analytics.ncm import ExogenousSpec, NCMSpec
from polisyos.runtime.quality.correlated_policy_stress import (
    BinaryShockLaw,
    CorrelatedPolicyStressComparison,
    CorrelatedPolicyStressRead,
    CorrelatedPolicyStressRequest,
    CorrelatedStressGroup,
    execute_correlated_policy_stress,
    read_correlated_policy_stress,
)
from polisyos.runtime.quality.n5_modelwise_program_comparison import execute_modelwise_program
from tests.unit.runtime.quality.test_l05_causal_structure_qualification import _equation
from tests.unit.runtime.quality.test_n5_modelwise_program_comparison import (
    build_modelwise_selection,
)

_GROUP = "wartime_msme"
_SMALL = "small_mobility_constrained"
_OUTCOME = "service_coverage"
_SHOCKS = ("capacity_shock", "demand_shock")
_STRESSES = ((0, 0), (1, 0), (0, 1), (1, 1))


def _expected(slope: int, income: Fraction, first: int, second: int) -> Fraction:
    return Fraction(7, 8) - Fraction(3 * (first + second), 16) + slope * (income - 2) / 8


def _scm(slope: int) -> NCMSpec:
    equations = (
        _equation(_SHOCKS[0]),
        _equation(_SHOCKS[1]),
        _equation("income", intercept=2.0),
        _equation("balance", intercept=2.0),
        _equation("load", intercept=-2.0, coefficients={_SHOCKS[1]: 1.0, "income": 1.0}),
        _equation(
            _OUTCOME,
            intercept=0.875 - slope / 4,
            coefficients={_SHOCKS[0]: -0.1875, _SHOCKS[1]: -0.1875, "income": slope / 8},
        ),
    )
    return NCMSpec(
        endogenous_vars=[equation.variable for equation in equations],
        exogenous_specs=[
            ExogenousSpec(variable=equation.exogenous, associated_endogenous=equation.variable)
            for equation in equations
        ],
        structural_equations=list(equations),
        is_acyclic=True,
        independence_model="dag_markov",
        fit_method="finite_observational_equivalence",
    )


@pytest.fixture
def executed_stress_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[FileSystemCAS, CorrelatedPolicyStressRequest]:
    """Build a single selected compiled design with two SCMs and two native cohorts."""
    observations = tuple(
        {
            _SHOCKS[0]: float(first),
            _SHOCKS[1]: float(second),
            "income": 2.0,
            "balance": 2.0,
            "load": float(second),
            _OUTCOME: float(_expected(1, Fraction(2), first, second)),
        }
        for first, second in _STRESSES
    )
    (_, store, common, _), small = build_modelwise_selection(
        tmp_path,
        monkeypatch,
        structures=(_scm(1), _scm(-1)),
        evidence_rows=observations,
        other_population=_SMALL,
        outcome=_OUTCOME,
    )
    assert small is not None
    law = BinaryShockLaw(neither=".65", first_only=".15", second_only=".15", together=".05")
    request = CorrelatedPolicyStressRequest(
        case_id="capacity-demand",
        risk_owner="local-profile-reviewer",
        risk_rule_version="protected-coverage-floor-v1",
        horizon_start=date(2026, 5, 24),
        horizon_end=date(2026, 12, 31),
        knowledge_cutoff=datetime(2026, 5, 24, 12, tzinfo=UTC),
        outcome=_OUTCOME,
        unit="probability",
        objective_population=_GROUP,
        shock_variables=_SHOCKS,
        groups=(
            CorrelatedStressGroup(
                population_scope=_GROUP,
                comparison_ref=execute_modelwise_program(store, common),
                minimum_outcome=Decimal(".375"),
                shock_law=law,
            ),
            CorrelatedStressGroup(
                population_scope=_SMALL,
                comparison_ref=execute_modelwise_program(store, small),
                minimum_outcome=Decimal(".4"),
                shock_law=law,
            ),
        ),
        switch_cost=Decimal(17),
        switch_budget=Decimal(21),
        cost_unit="USD",
    )
    return store, request


def _cli(path: Path, flag: str, payload_path: Path) -> CorrelatedPolicyStressRead:
    completed = subprocess.run(
        (
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "compare-policy-stress",
            "--cas-root",
            str(path / "cas"),
            flag,
            str(payload_path),
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return CorrelatedPolicyStressRead.model_validate_json(completed.stdout)


def _independent_contract(
    result: CorrelatedPolicyStressRead, primary_weights: tuple[Fraction, ...]
) -> None:
    for slope, branch in zip((1, -1), result.branches, strict=True):
        for group in branch.group_results:
            income = {"enacted": Fraction(5, 2), "alternative": Fraction(3)}[group.arm]
            expected = tuple(_expected(slope, income, first, second) for first, second in _STRESSES)
            assert tuple(Fraction(cell.outcome) for cell in group.cells) == expected
            weights = (
                primary_weights
                if group.population_scope == _SMALL
                else (Fraction(".65"), Fraction(".15"), Fraction(".15"), Fraction(".05"))
            )
            assert tuple(Fraction(cell.probability) for cell in group.cells) == weights
            assert Fraction(group.weighted_mean) == sum(
                value * probability for value, probability in zip(expected, weights, strict=True)
            )
            floor = Fraction(".4") if group.population_scope == _SMALL else Fraction(".375")
            assert Fraction(group.worst_margin) == min(expected) - floor
            assert Fraction(group.breach_probability) == sum(
                probability
                for value, probability in zip(expected, weights, strict=True)
                if value < floor
            )


def _persist_json(path: Path, value: CorrelatedPolicyStressRequest | ArtifactRef) -> None:
    path.write_text(value.model_dump_json(indent=2) + "\n", encoding="utf-8")


def test_exact_foundry_trials_keep_joint_tail_and_model_disagreement_visible(
    executed_stress_request: tuple[FileSystemCAS, CorrelatedPolicyStressRequest],
    tmp_path: Path,
) -> None:
    store, request = executed_stress_request
    path = tmp_path / "correlated-request.json"
    _persist_json(path, request)
    produced = _cli(tmp_path, "--request", path)
    selector = tmp_path / "correlated-report-ref.json"
    _persist_json(selector, produced.result_ref)
    result = _cli(tmp_path, "--read", selector)
    assert result == produced
    (tmp_path / "correlated-fresh-reader.json").write_text(
        result.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    _independent_contract(
        result, (Fraction(".65"), Fraction(".15"), Fraction(".15"), Fraction(".05"))
    )
    assert result.compile_report_ref.manifest_profile_sha256 is not None
    assert result.request.knowledge_cutoff.isoformat() == "2026-05-24T12:00:00+00:00"
    assert result.request.horizon_end == date(2026, 12, 31)
    assert tuple(branch.preferred_arms for branch in result.branches) == (
        ("alternative",),
        ("enacted",),
    )
    assert result.structural_improvement_range == (Decimal("-.0625"), Decimal(".0625"))
    affected = result.branches[1].group_results[3]
    assert affected.population_scope == _SMALL
    assert affected.minimal_breaches == ("together",)
    assert affected.worst_margin == Decimal("-.025")
    assert all(cell.floor_margin >= 0 for cell in affected.cells[:3])
    assert result.robust_arms == ("enacted",)
    assert result.common_preferred_arms == ()
    assert result.next_step == "retain_enacted"
    assert result.distinguishing_observation is not None
    assert result.distinguishing_observation.predicted_effects == (
        Decimal(".0625"),
        Decimal("-.0625"),
    )
    assert result.request.switch_cost == 17

    lower_cost_room = request.model_copy(update={"switch_budget": Decimal(10)})
    budget = read_correlated_policy_stress(
        store, execute_correlated_policy_stress(store, lower_cost_room)
    )
    assert budget.additional_switch_budget == 7
    assert budget.common_preferred_arms == ("enacted",)

    # Keep each marginal at .20, all native cell outcomes, and the mean. Move
    # only the protected group's probability mass between joint configurations.
    law = BinaryShockLaw(neither=".61", first_only=".19", second_only=".19", together=".01")
    shifted_group = request.groups[1].model_copy(update={"shock_law": law})
    changed = request.model_copy(update={"groups": (request.groups[0], shifted_group)})
    changed_path = tmp_path / "low-dependence-request.json"
    _persist_json(changed_path, changed)
    changed_result = _cli(tmp_path, "--request", changed_path)
    (tmp_path / "low-dependence-reader.json").write_text(
        changed_result.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    _independent_contract(
        changed_result, (Fraction(".61"), Fraction(".19"), Fraction(".19"), Fraction(".01"))
    )
    changed_affected = changed_result.branches[1].group_results[3]
    assert changed_affected.weighted_mean == affected.weighted_mean
    assert affected.breach_probability == Decimal(".05")
    assert changed_affected.breach_probability == Decimal(".01")
    assert changed_result.branches[1].group_results[:2] == result.branches[1].group_results[:2]

    manifest = store.get_manifest(result.result_ref)
    original = CorrelatedPolicyStressComparison.model_validate(
        load_core_json_artifact(store, result.result_ref)
    )
    stale_ref = store.put_json(
        original.model_copy(update={"request": changed}),
        PutOptions(
            kind=result.result_ref.kind,
            media_type=result.result_ref.media_type,
            schema=manifest.artifact_schema,
            inputs=manifest.inputs,
        ),
        canon_spec=CanonSpec(forbid_floats=False, forbid_nan_inf=True),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="correlated_stress_stale_summary"):
        read_correlated_policy_stress(store, stale_ref)

    wrong_horizon = request.model_copy(update={"horizon_end": date(2027, 1, 1)})
    with pytest.raises(ValueError, match="correlated_stress_native_horizon_mismatch"):
        execute_correlated_policy_stress(store, wrong_horizon)
    wrong_group = request.groups[1].model_copy(update={"population_scope": "unmeasured_cohort"})
    with pytest.raises(ValueError, match="correlated_stress_population_scope_mismatch"):
        execute_correlated_policy_stress(
            store, request.model_copy(update={"groups": (request.groups[0], wrong_group)})
        )
    # Load copies demand in every retained baseline row. In the SCM it is a
    # descendant of policy income, so the same weighted strata are invalid.
    dependent_axis = request.model_copy(update={"shock_variables": (_SHOCKS[0], "load")})
    with pytest.raises(ValueError, match="correlated_stress_shock_scope_not_pre_treatment"):
        execute_correlated_policy_stress(store, dependent_axis)
