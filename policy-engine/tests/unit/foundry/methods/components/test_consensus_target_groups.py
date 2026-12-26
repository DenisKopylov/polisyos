from __future__ import annotations

import numpy as np

from polisyos.foundry.agent_sim.world import (
    InterventionSpec,
    SyntheticWorld,
    SyntheticWorldDGP,
    TruthSpec,
    WorldFamily,
)
from polisyos.foundry.methods.components.consensus import (
    ConsensusTarget,
    EstimandSpec,
    run_cross_method_consensus,
)


def _target(
    result_id: str,
    *,
    horizon: str = "one_month",
    point: float = 0.2,
) -> ConsensusTarget:
    return ConsensusTarget(
        result_id=result_id,
        method_family="test",
        method_name=result_id,
        estimand=EstimandSpec(
            query_id="query_1",
            estimand_id="effect_1",
            outcome="outcome",
            treatment_or_exposure="treatment",
            population="region_a",
            time_horizon=horizon,
        ),
        target_kind="causal_effect",
        point=np.asarray([point], dtype=float),
        covariance=np.asarray([[0.04]], dtype=float),
    )


def test_consensus_keeps_distinct_targets_separate_and_non_admitting() -> None:
    report = run_cross_method_consensus(
        {"query_id": "query_1"},
        (
            _target("short", horizon="one_week"),
            _target("long", horizon="one_month", point=0.5),
        ),
    )

    assert report.status == "not_comparable"
    assert report.recommendation_allowed is False
    assert report.estimand_id is None
    assert {group.method_ids for group in report.target_groups} == {("long",), ("short",)}
    assert all(group.status == "not_enough_methods" for group in report.target_groups)
    assert any(not pair.comparable for pair in report.pairwise)


def test_consensus_reports_each_group_when_one_target_has_multiple_methods() -> None:
    report = run_cross_method_consensus(
        {"query_id": "query_1"},
        (
            _target("same_a"),
            _target("same_b", point=0.21),
            _target("other_horizon", horizon="one_year"),
        ),
    )

    assert report.status == "not_comparable"
    assert report.recommendation_allowed is False
    assert {group.method_ids for group in report.target_groups} == {
        ("same_a", "same_b"),
        ("other_horizon",),
    }
    same_target_group = next(group for group in report.target_groups if len(group.method_ids) == 2)
    assert same_target_group.status == "pass"
    assert same_target_group.recommendation_allowed is True
    assert set(report.noncomparable_method_ids) == {"same_a", "same_b", "other_horizon"}


def test_consensus_refuses_unavailable_target_even_when_other_methods_agree() -> None:
    report = run_cross_method_consensus(
        {"query_id": "query_1"},
        (
            _target("same_a"),
            _target("same_b", point=0.21),
            {"result_id": "unavailable"},
        ),
    )

    assert report.status == "not_comparable"
    assert report.recommendation_allowed is False
    assert "unavailable" in report.unavailable_method_reasons
    assert "unavailable" in report.noncomparable_method_ids
    assert len(report.target_groups) == 1
    assert report.target_groups[0].status == "pass"


def test_world_ate_att_scope_mismatch_refuses_even_when_values_coincide() -> None:
    """Compare exact ATE/ATT from one world and reject population substitution."""
    spec = SyntheticWorldDGP(
        world_id="task-19-15-ate-att-cross-sectional-v1",
        world_spec_version="1.0.0",
        family=WorldFamily.CROSS_SECTIONAL,
        seed=19015,
        n_units=512,
        n_features=2,
        noise_scale=0.4,
        treatment_effect=0.7,
        heterogeneity_scale=1.2,
        confounding_strength=0.8,
        intervention=InterventionSpec(treatment_share=0.5),
        truth=TruthSpec(
            include_bayesian=False,
            include_ml=False,
            include_forecasting=False,
            include_econometrics=False,
            include_survey=False,
            include_distributional=False,
            include_causal=True,
        ),
        metadata={
            "population": "all sampled units",
            "outcome_units": "synthetic outcome units",
        },
    )
    world = SyntheticWorld.from_spec(spec)
    sample = world.sample(split="all", observed=False)
    truth = world.truth(targets=("causal.ate", "causal.att", "causal.atc"))
    y0 = np.asarray(sample.columns["potential_outcome_0"], dtype=float)
    y1 = np.asarray(sample.columns["potential_outcome_1"], dtype=float)
    treatment = np.asarray(sample.columns["treatment"], dtype=int)
    unit_ids = np.asarray(sample.columns["unit_id"])
    ite = y1 - y0
    ate = float(np.mean(ite))
    att = float(np.mean(ite[treatment == 1]))

    assert sample.row_count == spec.n_units == len(unit_ids)
    assert len(np.unique(unit_ids)) == spec.n_units
    assert set(np.unique(treatment)) == {0, 1}
    assert truth.config_hash == sample.config_hash == spec.config_hash()
    assert truth.world_spec_version == spec.world_spec_version
    np.testing.assert_allclose(truth.targets["causal.ate"]["value"], ate, rtol=0.0, atol=1e-12)
    np.testing.assert_allclose(truth.targets["causal.att"]["value"], att, rtol=0.0, atol=1e-12)
    assert abs(ate - att) > 1e-8

    # The shared query binds world version/configuration (including intervention),
    # sample period, treatment, outcome, and units; the population is the discriminator.
    query_id = (
        f"{truth.world_id}:{truth.world_spec_version}:{truth.config_hash}:"
        "single_cross_section:do(treatment)"
    )
    ate_estimand = EstimandSpec(
        query_id=query_id,
        estimand_id="causal.ate",
        outcome="outcome",
        treatment_or_exposure="do(treatment)",
        population="all_sampled_units",
        time_horizon="single_cross_section",
        unit="synthetic_outcome_units",
    )
    att_estimand = EstimandSpec(
        query_id=query_id,
        estimand_id="causal.att",
        outcome="outcome",
        treatment_or_exposure="do(treatment)",
        population="realized_treated_units",
        time_horizon="single_cross_section",
        unit="synthetic_outcome_units",
    )

    def target(result_id: str, estimand: EstimandSpec, value: float) -> ConsensusTarget:
        return ConsensusTarget(
            result_id=result_id,
            method_family="test",
            method_name=result_id,
            estimand=estimand,
            target_kind="causal_effect",
            point=np.asarray([value], dtype=float),
            covariance=np.asarray([[0.04]], dtype=float),
        )

    world_ate = target("world_ate", ate_estimand, ate)
    world_att = target("world_att", att_estimand, att)
    mismatch = run_cross_method_consensus(
        {"query_id": query_id},
        (world_ate, world_att),
    )
    assert mismatch.status == "not_comparable"
    assert mismatch.recommendation_allowed is False
    assert set(mismatch.noncomparable_method_ids) == {"world_ate", "world_att"}
    assert {group.method_ids for group in mismatch.target_groups} == {
        ("world_ate",),
        ("world_att",),
    }
    assert len(mismatch.pairwise) == 1 and not mismatch.pairwise[0].comparable

    same_value_wrong_population = target("att_value_on_ate_scope", att_estimand, ate)
    equal_value_mismatch = run_cross_method_consensus(
        {"query_id": query_id},
        (world_ate, same_value_wrong_population),
    )
    assert equal_value_mismatch.status == "not_comparable"
    assert equal_value_mismatch.recommendation_allowed is False

    same_scope_ate = target("same_scope_ate", ate_estimand, ate)
    positive_control = run_cross_method_consensus(
        {"query_id": query_id},
        (world_ate, same_scope_ate),
    )
    assert positive_control.status == "pass"
    assert positive_control.recommendation_allowed is True
    assert positive_control.target_groups[0].estimand == ate_estimand
