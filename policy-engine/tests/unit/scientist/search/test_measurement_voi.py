from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts import ArtifactRef, input_ref_from_artifact_ref
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.runtime.quality.acquisition_planner import (
    AcquisitionGap,
    AcquisitionGapType,
    AcquisitionStrategy,
    AuthorityLevel,
    MeasurementVOIRankingBinding,
)
from polisyos.scientist.methods.search.measurement_voi import (
    MEASUREMENT_BASIS_REF,
    MEASUREMENT_COST_REF,
    MEASUREMENT_EXPERIMENT_REF,
    MeasurementAlternative,
    MeasurementCostBasis,
    MeasurementDecisionBasis,
    MeasurementExperiment,
    MeasurementObjective,
    MeasurementScope,
    append_measurement_decision,
    persist_measurement_input,
    read_measurement_decision,
)
from polisyos.scientist.methods.search.voi_models import VOIRunReport
from polisyos.scientist.methods.search.voi_scheduler import (
    load_voi_run_report,
    persist_voi_run_report,
)


@pytest.fixture
def store(tmp_path: Path) -> FileSystemCAS:
    return FileSystemCAS(tmp_path / "cas")


def _scope() -> MeasurementScope:
    return MeasurementScope(
        measure="service coverage",
        unit="loss points",
        estimand="population service loss over 30 days",
        population="eligible households",
        horizon_days=30,
        denominator={"all": 100},
    )


def _basis(*, bind_target: bool = True) -> MeasurementDecisionBasis:
    target_digest: str | None = None
    if bind_target:
        target_gap = AcquisitionGap(
            gap_id="gap:coverage-choice-v1",
            gap_type=AcquisitionGapType.ACADEMIC_SCHOLAR_SUPPORT,
            claim_ref="claim:coverage-choice-v1",
            authority_level=AuthorityLevel.RESEARCH,
        )
        target_digest = MeasurementVOIRankingBinding.target_digest(
            run_id="run:coverage-choice-v1",
            gap=target_gap,
            strategy=AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            objective_id="decision_loss",
        )
    return MeasurementDecisionBasis(
        decision_id="coverage-choice-v1",
        decision_owner="coverage policy owner",
        as_of=datetime(2026, 4, 1, tzinfo=UTC),
        scope=_scope(),
        policy_rule="coverage-choice/1",
        state_probabilities={"H": 0.5, "L": 0.5},
        group_loss_ceilings={"all": 10},
        alternatives={
            "A": MeasurementAlternative(
                kind="act_now",
                legal_status="permitted",
                loss_by_state_and_group={"H": {"all": 0}, "L": {"all": 4}},
            ),
            "B": MeasurementAlternative(
                kind="status_quo",
                legal_status="permitted",
                loss_by_state_and_group={"H": {"all": 3}, "L": {"all": 0}},
            ),
            "contingent": MeasurementAlternative(
                kind="contingent",
                legal_status="permitted",
                loss_by_state_and_group={"H": {"all": 5}, "L": {"all": 5}},
            ),
            "trial": MeasurementAlternative(
                kind="reversible_trial",
                legal_status="permitted",
                loss_by_state_and_group={"H": {"all": 5}, "L": {"all": 5}},
            ),
            "wait": MeasurementAlternative(
                kind="wait",
                legal_status="permitted",
                loss_by_state_and_group={"H": {"all": 5}, "L": {"all": 5}},
            ),
        },
        objectives={
            "decision_loss": MeasurementObjective(loss_unit="loss points", group_weights={"all": 1})
        },
        current_evidence=(),
        acquisition_target_digest=target_digest,
    )


def _source(store: FileSystemCAS, name: str, original: ArtifactRef | None = None) -> ArtifactRef:
    return store.put_json(
        {"sample_release": name},
        PutOptions(
            kind="fabric.measurement_source",
            media_type="application/json",
            inputs=[]
            if original is None
            else [input_ref_from_artifact_ref(original, role="source")],
        ),
        return_selected_profile=True,
    )


def _portfolio_source(store: FileSystemCAS, components: dict[str, ArtifactRef]) -> ArtifactRef:
    return store.put_json(
        {"portfolio": sorted(components)},
        PutOptions(
            kind="scientist.measurement_portfolio_source",
            media_type="application/json",
            inputs=[
                input_ref_from_artifact_ref(components[key], role=f"component:{key}")
                for key in sorted(components)
            ],
        ),
        return_selected_profile=True,
    )


def _component_experiment(
    store: FileSystemCAS,
    basis: MeasurementDecisionBasis,
    components: dict[str, ArtifactRef],
    *,
    correlated: bool = False,
) -> MeasurementExperiment:
    signals = {"00": {"first": "0", "second": "0"}, "11": {"first": "1", "second": "1"}}
    if correlated:
        law = {
            "H": {"00": 0.5, "11": 0.5},
            "L": {"00": 0.5, "11": 0.5},
        }
    else:
        signals = {
            "00": {"first": "0", "second": "0"},
            "11": {"first": "1", "second": "1"},
            "01": {"first": "0", "second": "1"},
            "10": {"first": "1", "second": "0"},
        }
        law = {
            "H": {"00": 0.5, "11": 0.5, "01": 0.0, "10": 0.0},
            "L": {"00": 0.0, "11": 0.0, "01": 0.5, "10": 0.5},
        }
    return MeasurementExperiment(
        decision_id=basis.decision_id,
        scope=basis.scope,
        source=_portfolio_source(store, components),
        source_addressee="portfolio source owner",
        access="feasible",
        required_precision=1,
        deliver_by=datetime(2026, 4, 10, tzinfo=UTC),
        on_time_probability=1,
        signal_probabilities=law,
        component_sources=components,
        component_scopes={key: _scope() for key in components},
        signal_components=signals,
    )


def _projection(
    store: FileSystemCAS,
    basis: MeasurementDecisionBasis,
    experiment: MeasurementExperiment,
    *,
    total_cost: float,
) -> dict[str, Any]:
    basis_ref = persist_measurement_input(store, basis)
    experiment_ref = persist_measurement_input(store, experiment)
    cost_ref = persist_measurement_input(
        store,
        MeasurementCostBasis(
            experiment_ref=experiment_ref,
            unit="loss points",
            access=total_cost,
            delivery_work=0,
            delay=0,
            opportunity=0,
            mitigation=0,
            cost_ceiling=total_cost,
        ),
    )
    selected = {
        MEASUREMENT_BASIS_REF: basis_ref,
        MEASUREMENT_EXPERIMENT_REF: experiment_ref,
        MEASUREMENT_COST_REF: cost_ref,
    }
    draft = VOIRunReport(
        run_id="joint-measurement-run", total_expected_cost=0, calibration_status="shadow"
    )
    report = append_measurement_decision(
        store,
        draft,
        basis_ref=basis_ref,
        experiment_ref=experiment_ref,
        cost_ref=cost_ref,
    )
    report_ref = persist_voi_run_report(store, report)
    reopened = load_voi_run_report(store, report_ref)
    result = read_measurement_decision(
        store,
        reopened,
        report_ref=report_ref,
        run_id=report.run_id,
        selected_inputs=selected,
    )
    assert result is not None
    return result.model_dump(mode="json")


def _independent_gross_value(
    state_law: dict[str, float],
    loss_by_action: dict[str, dict[str, float]],
    signal_law: dict[str, dict[str, float]],
) -> float:
    current = min(
        sum(state_law[state] * losses[state] for state in state_law)
        for losses in loss_by_action.values()
    )
    expected_after = 0.0
    signal_ids = set(next(iter(signal_law.values())))
    for signal_id in signal_ids:
        unnormalized = {
            state: state_law[state] * signal_law[state][signal_id] for state in state_law
        }
        probability = sum(unnormalized.values())
        if probability == 0:
            continue
        posterior = {state: weight / probability for state, weight in unnormalized.items()}
        expected_after += probability * min(
            sum(posterior[state] * losses[state] for state in state_law)
            for losses in loss_by_action.values()
        )
    return current - expected_after


def test_perfect_and_noisy_measurements_match_independent_13_08_loss_table(
    store: FileSystemCAS,
) -> None:
    state_law = {"H": 0.5, "L": 0.5}
    action_losses = {
        "A": {"H": 0, "L": 60},
        "B": {"H": 60, "L": 0},
        "contingent": {"H": 60, "L": 60},
        "trial": {"H": 60, "L": 60},
        "wait": {"H": 60, "L": 60},
    }
    base = _basis()
    basis = base.model_copy(
        update={
            "group_loss_ceilings": {"all": 100},
            "alternatives": {
                key: alternative.model_copy(
                    update={
                        "loss_by_state_and_group": {
                            state: {"all": action_losses[key][state]} for state in state_law
                        }
                    }
                )
                for key, alternative in base.alternatives.items()
            },
        }
    )
    signal_laws = {
        "perfect": {"H": {"h": 1, "l": 0}, "L": {"h": 0, "l": 1}},
        "noisy": {
            "H": {"h": 8 / 15, "l": 7 / 15},
            "L": {"h": 7 / 15, "l": 8 / 15},
        },
    }
    expected_gross = {"perfect": 30, "noisy": 2}

    for name, law in signal_laws.items():
        assert _independent_gross_value(state_law, action_losses, law) == pytest.approx(
            expected_gross[name]
        )
        experiment = MeasurementExperiment(
            decision_id=basis.decision_id,
            scope=basis.scope,
            source=_source(store, f"13.08-{name}"),
            source_addressee="teaching fixture source",
            access="feasible",
            required_precision=1,
            deliver_by=datetime(2026, 4, 10, tzinfo=UTC),
            on_time_probability=1,
            signal_probabilities=law,
        )
        objective = _projection(store, basis, experiment, total_cost=11)["objectives"][0]

        assert objective["evpi"] == pytest.approx(30)
        assert objective["gross_evsi"] == pytest.approx(expected_gross[name])
        assert objective["net_value"] == pytest.approx(expected_gross[name] - 11)
        assert objective["next_action"] == (
            "request_measurement" if name == "perfect" else "continue_current"
        )
        assert (objective["request"] is not None) is (name == "perfect")


def test_joint_portfolio_changes_choice_after_full_cost_and_reaches_reader(
    store: FileSystemCAS,
) -> None:
    basis = _basis()
    first = _source(store, "first-measurement")
    second = _source(store, "second-measurement")
    law = {
        "H": {"00": 0.5, "11": 0.5, "01": 0.0, "10": 0.0},
        "L": {"00": 0.0, "11": 0.0, "01": 0.5, "10": 0.5},
    }
    marginal = {"H": {"0": 0.5, "1": 0.5}, "L": {"0": 0.5, "1": 0.5}}
    losses = {"A": {"H": 0, "L": 4}, "B": {"H": 3, "L": 0}}
    for index in (0, 1):
        projected = {
            state: {
                bit: sum(weight for signal, weight in outcomes.items() if signal[index] == bit)
                for bit in ("0", "1")
            }
            for state, outcomes in law.items()
        }
        assert projected == marginal
        assert _independent_gross_value(basis.state_probabilities, losses, projected) == 0
    assert _independent_gross_value(basis.state_probabilities, losses, law) == pytest.approx(1.5)

    first_only = MeasurementExperiment(
        decision_id=basis.decision_id,
        scope=basis.scope,
        source=first,
        source_addressee="first source owner",
        access="feasible",
        required_precision=1,
        deliver_by=datetime(2026, 4, 10, tzinfo=UTC),
        on_time_probability=1,
        signal_probabilities=marginal,
    )
    second_only = first_only.model_copy(
        update={"source": second, "source_addressee": "second owner"}
    )
    for single in (first_only, second_only):
        outcome = _projection(store, basis, single, total_cost=0.625)["objectives"][0]
        assert outcome["gross_evsi"] == 0
        assert outcome["net_value"] == pytest.approx(-0.625)
        assert outcome["next_action"] == "continue_current"
        assert outcome["request"] is None

    components = {"first": first, "second": second}
    pair = _component_experiment(store, basis, components)
    outcome = _projection(store, basis, pair, total_cost=1.25)["objectives"][0]
    assert outcome["gross_evsi"] == pytest.approx(1.5)
    assert outcome["net_value"] == pytest.approx(0.25)
    assert outcome["next_action"] == "request_measurement"
    request = outcome["request"]
    assert request["source"] == pair.source.model_dump(mode="json")
    assert request["acquisition_target_digest"] == basis.acquisition_target_digest
    assert request["reason_code"] == "positive_net_value_decision_changing_signal"
    assert request["component_sources"] == {
        key: ref.model_dump(mode="json") for key, ref in components.items()
    }
    assert request["changes"]
    assert all(signal["component_signals"] for signal in request["changes"])


def test_positive_measurement_without_target_remains_unbound_advisory(store: FileSystemCAS) -> None:
    basis = _basis(bind_target=False)
    pair = _component_experiment(
        store, basis, {"first": _source(store, "first"), "second": _source(store, "second")}
    )

    projection = _projection(store, basis, pair, total_cost=1.25)
    result = projection["objectives"][0]

    assert result["gross_evsi"] == pytest.approx(1.5)
    assert result["net_value"] == pytest.approx(0.25)
    assert projection["status"] == "available"
    assert result["next_action"] == "request_measurement"
    assert result["limitation"] is None
    assert result["request"] is not None
    assert "acquisition_target_digest" not in result["request"]
    assert result["request"]["reason_code"] == "positive_net_value_decision_changing_signal"


def test_request_is_invariant_to_alternative_input_order(store: FileSystemCAS) -> None:
    basis = _basis()
    pair = _component_experiment(
        store, basis, {"first": _source(store, "first"), "second": _source(store, "second")}
    )
    reordered = basis.model_copy(
        update={"alternatives": dict(reversed(tuple(basis.alternatives.items())))}
    )

    original = _projection(store, basis, pair, total_cost=1.25)["objectives"][0]
    permuted = _projection(store, reordered, pair, total_cost=1.25)["objectives"][0]

    assert original["next_action"] == permuted["next_action"] == "request_measurement"
    assert original["net_value"] == permuted["net_value"] == pytest.approx(0.25)
    assert original["request"] == permuted["request"]


def test_measurement_due_at_horizon_is_refused_with_reason(store: FileSystemCAS) -> None:
    basis = _basis()
    pair = _component_experiment(
        store, basis, {"first": _source(store, "first"), "second": _source(store, "second")}
    ).model_copy(update={"deliver_by": basis.as_of + timedelta(days=30)})

    projection = _projection(store, basis, pair, total_cost=0.25)
    result = projection["objectives"][0]

    assert result["request"] is None
    assert result["next_action"] == "continue_current"
    assert result["limitation"] == "measurement_deadline_outside_decision_horizon"
    assert "measurement_deadline_outside_decision_horizon" in projection["reasons"]


def test_correlated_pair_without_new_signal_is_not_recommended(store: FileSystemCAS) -> None:
    basis = _basis()
    components = {"first": _source(store, "first"), "second": _source(store, "second")}
    outcome = _projection(
        store,
        basis,
        _component_experiment(store, basis, components, correlated=True),
        total_cost=1.25,
    )["objectives"][0]
    assert outcome["gross_evsi"] == 0
    assert outcome["net_value"] == pytest.approx(-1.25)
    assert outcome["next_action"] == "continue_current"
    assert outcome["request"] is None
    assert outcome["limitation"] == "measurement_signal_does_not_change_current_options"


def test_shared_raw_ancestry_and_unknown_joint_law_remain_limited(store: FileSystemCAS) -> None:
    basis = _basis()
    shared_raw = _source(store, "shared-raw")
    duplicated = {
        "first": _source(store, "first-copy", shared_raw),
        "second": _source(store, "second-copy", shared_raw),
    }
    duplicate_result = _projection(
        store, basis, _component_experiment(store, basis, duplicated), total_cost=1.25
    )
    assert duplicate_result["status"] == "limited"
    assert "measurement_source_independence_unestablished" in duplicate_result["reasons"]
    assert duplicate_result["objectives"][0]["request"] is None

    unknown = _component_experiment(
        store,
        basis,
        {"first": _source(store, "unknown-first"), "second": _source(store, "unknown-second")},
    ).model_copy(update={"signal_probabilities": None, "signal_components": None})
    unknown_result = _projection(store, basis, unknown, total_cost=1.25)
    assert unknown_result["status"] == "limited"
    assert "expected_signal_effect_unestablished" in unknown_result["reasons"]
    assert unknown_result["objectives"][0]["request"] is None

    scoped_components = {
        "first": _source(store, "scoped-first"),
        "second": _source(store, "scoped-second"),
    }
    scoped = _component_experiment(store, basis, scoped_components).model_copy(
        update={
            "component_scopes": {
                "first": _scope(),
                "second": _scope().model_copy(update={"population": "different households"}),
            }
        }
    )
    scope_result = _projection(store, basis, scoped, total_cost=1.25)
    assert scope_result["status"] == "limited"
    assert "measurement_component_scope_unestablished" in scope_result["reasons"]
    assert scope_result["objectives"][0]["request"] is None


def test_orphan_component_scope_cannot_be_read_as_a_single_source(store: FileSystemCAS) -> None:
    basis = _basis()
    pair = _component_experiment(
        store, basis, {"first": _source(store, "first"), "second": _source(store, "second")}
    )
    # Preserve the actual stored scope map but remove the sources and joint mapping.
    damaged = pair.model_copy(update={"component_sources": {}, "signal_components": None})
    assert damaged.component_scopes
    result = _projection(store, basis, damaged, total_cost=1.25)
    assert result["status"] == "limited"
    assert f"{MEASUREMENT_EXPERIMENT_REF}_unresolved" in result["reasons"]
    assert not any(objective["request"] for objective in result["objectives"])


def test_break_even_full_cost_removes_pair_recommendation(store: FileSystemCAS) -> None:
    basis = _basis()
    pair = _component_experiment(
        store, basis, {"first": _source(store, "first"), "second": _source(store, "second")}
    )
    outcome = _projection(store, basis, pair, total_cost=1.5)["objectives"][0]
    assert outcome["gross_evsi"] == pytest.approx(1.5)
    assert outcome["net_value"] == 0
    assert outcome["next_action"] == "continue_current"
    assert outcome["request"] is None
    assert outcome["limitation"] == "measurement_net_value_not_positive"
