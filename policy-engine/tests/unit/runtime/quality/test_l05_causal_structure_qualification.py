"""Qualify a finite observationally equivalent pair through the N5 producer and reader."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path

import pytest

from polisyos.core.artifacts import FileSystemCAS, ensure_ir_artifact_store
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.ir.analytics.ncm import (
    ExogenousSpec,
    NCMSpec,
    StructuralEquation,
    load_ncm_spec_default_view,
    persist_ncm_spec,
)
from polisyos.runtime.quality.generation_cycle import (
    load_joint_simulation_result,
    persist_joint_simulation_result,
)
from polisyos.runtime.quality.joint_simulation_horizon import (
    EnginePlan,
    HorizonSpec,
    JointSimulationHorizonController,
    NCMConditionalComparatorProfile,
)
from tests.unit.runtime.quality.test_joint_simulation_horizon import _atom, _request

_OUTCOME = "firm_survival"


def _equation(
    variable: str, *, intercept: float = 0.0, coefficients: dict[str, float] | None = None
) -> StructuralEquation:
    coefficients = coefficients or {}
    return StructuralEquation(
        variable=variable,
        parents=list(coefficients),
        exogenous=f"u_{variable}",
        equation_type="linear",
        equation_params={"intercept": intercept, "coefficients": coefficients},
    )


def _structure(outcome_parents: dict[str, float]) -> NCMSpec:
    equations = [
        _equation("credit_precondition"),
        _equation("income_delta", coefficients={"credit_precondition": 1.0}),
        _equation("mediated_credit", coefficients={"income_delta": 1.0}),
        _equation(_OUTCOME, intercept=0.25, coefficients=outcome_parents),
    ]
    return NCMSpec(
        endogenous_vars=[equation.variable for equation in equations],
        exogenous_specs=[
            ExogenousSpec(variable=equation.exogenous, associated_endogenous=equation.variable)
            for equation in equations
        ],
        structural_equations=equations,
        is_acyclic=True,
        independence_model="dag_markov",
        fit_method="declared_finite_qualification",
    )


def _independent_risk(direct: bool, credit_precondition: int, program: int) -> Fraction:
    # Bernoulli outcome risk evaluated over the exact two equally weighted strata.
    if direct:
        return Fraction(1 + credit_precondition + program, 4)
    return Fraction(1 + 3 * credit_precondition - program, 4)


def test_same_observations_allow_opposite_n5_program_rankings(tmp_path: Path) -> None:
    original = _request()
    store = FileSystemCAS(tmp_path / "causal-cas")
    reader_store = FileSystemCAS(tmp_path / "causal-cas")
    structures = (
        _structure({"credit_precondition": 0.25, "income_delta": 0.25}),
        _structure({"credit_precondition": 0.75, "mediated_credit": -0.25}),
    )
    population = (0, 1)
    observational_risks = tuple(
        tuple(_independent_risk(direct, credit, credit) for credit in population)
        for direct in (True, False)
    )
    assert observational_risks == ((Fraction(1, 4), Fraction(3, 4)),) * 2
    evidence = tuple(
        {
            "credit_precondition": float(credit),
            "income_delta": float(credit),
            "mediated_credit": float(credit),
            _OUTCOME: float(risk),
        }
        for credit, risk in zip(population, observational_risks[0], strict=True)
    )

    def run(spec: NCMSpec, program: int, observation: dict[str, float], replications: int) -> float:
        atom = _atom(
            intervention_id="enacted_income_program",
            causal_variable="agents.income",
            engine_variable="income_delta",
            value=float(program),
            world_model_record_ref=original.world_model_record_ref,
        )
        request = original.model_copy(
            update={
                "intervention_atoms": (atom,),
                "engine_plan": (
                    EnginePlan(
                        engine_kind="ncm_parallel_worlds",
                        objective_ref="objective://firm-survival",
                        ncm_spec=spec,
                        variable_map={"agents.income": "income_delta"},
                    ),
                ),
                "horizon": HorizonSpec(start=0, end=0),
                "baseline_state": observation,
                "evidence_state": observation,
                "comparator_profile": NCMConditionalComparatorProfile(
                    outcome_units={_OUTCOME: "probability"}
                ),
                "replications": replications,
                "seed": 23,
            }
        )
        produced = JointSimulationHorizonController().run(request)
        ref = persist_joint_simulation_result(produced, store=store)
        reopened = load_joint_simulation_result(
            ref,
            store=reader_store,
            expected_request=request,
            expected_receipt_payload_hash=produced.receipt.payload_hash,
        )
        comparator = reopened.diagnostics["ncm_conditional_comparator"]
        assert comparator["input"]["interventions"] == [{}]
        assert comparator["request"]["engine_plan"]["ncm_spec"] == spec.model_dump(mode="json")
        assert all(
            sample["outcomes"][_OUTCOME] == pytest.approx(observation[_OUTCOME])
            for sample in comparator["result"]["samples"]
        )
        assert reopened.uncertainty_kind == "K_sim"
        assert reopened.world_credal_state_before == reopened.world_credal_state_after
        point = reopened.trajectory_for("joint", (atom.intervention_id,)).points[0]
        assert point.engine_state["intervention"] == {"income_delta": program}
        return point.outcomes[_OUTCOME]

    def estimates(replications: int) -> tuple[tuple[float, float], ...]:
        results = []
        for direct, model in zip((True, False), models, strict=True):
            policy_risks = []
            for program in (0, 1):
                actual = tuple(run(model, program, item, replications) for item in evidence)
                expected = tuple(
                    _independent_risk(direct, credit, program) for credit in population
                )
                assert actual == pytest.approx(tuple(map(float, expected)))
                policy_risks.append(sum(actual) / len(population))
            results.append(tuple(policy_risks))
        return tuple(results)

    with tenant_scope(None, tenant_id="tenant-l05-causal", cell_id="l05-causal"):
        refs = tuple(
            persist_ncm_spec(ensure_ir_artifact_store(store), model) for model in structures
        )
        assert len({str(ref.artifact_id) for ref in refs}) == 2
        models = tuple(
            load_ncm_spec_default_view(ensure_ir_artifact_store(reader_store), ref) for ref in refs
        )
        effects = estimates(replications=1)
        assert effects == ((0.375, 0.625), (0.625, 0.375))
        assert estimates(replications=3) == effects
        contrasts = tuple(alternative - enacted for enacted, alternative in effects)
        assert (min(contrasts), max(contrasts)) == (-0.25, 0.25)
        # A controlled change of the enacted program alters the baseline pairing.
        changed_enacted = tuple(
            sum(run(model, 1, item, 1) for item in evidence) / len(population) for model in models
        )
        assert changed_enacted == tuple(alternative for _, alternative in effects)
        assert changed_enacted != tuple(enacted for enacted, _ in effects)

    # At the same observed credit stratum, a controlled do(income=1) separates the models.
    assert _independent_risk(True, 0, 1) == Fraction(1, 2)
    assert _independent_risk(False, 0, 1) == Fraction(0)
