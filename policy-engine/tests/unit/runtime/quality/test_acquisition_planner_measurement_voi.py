from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts import input_ref_from_artifact_ref
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.data_requirement import (
    DataQualityMinimums,
    DataRequirementScope,
    DataRequirementSpec,
)
from polisyos.runtime.quality.acquisition_planner import (
    AcquisitionGap,
    AcquisitionGapType,
    AcquisitionStrategy,
    AuthorityLevel,
    MeasurementVOIRankingBinding,
    _ranked_voi_by_gap,
    plan_evidence_acquisition,
    requirement_gaps_from_compiled_specs,
)
from polisyos.runtime.quality.producer_pipeline import _requirement_gap_acquisition_report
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
from polisyos.scientist.methods.search.voi_models import (
    VOIDecisionRecord,
    VOIDecisionType,
    VOIRunReport,
    acquisition_voi_metadata,
)
from polisyos.scientist.methods.search.voi_scheduler import (
    load_voi_run_report,
    persist_voi_run_report,
)

_AS_OF = datetime.now(UTC).replace(microsecond=0)
_DELIVER_BY = _AS_OF + timedelta(days=5)


@pytest.fixture
def store(tmp_path: Path) -> FileSystemCAS:
    return FileSystemCAS(tmp_path / "cas")


def _scope() -> MeasurementScope:
    return MeasurementScope(
        measure="service coverage",
        unit="loss points",
        estimand="eligible household service loss over thirty days",
        population="eligible households",
        horizon_days=30,
        denominator={"all": 100},
    )


def _basis(decision_id: str = "coverage-decision-v1") -> MeasurementDecisionBasis:
    return MeasurementDecisionBasis(
        decision_id=decision_id,
        decision_owner="coverage policy owner",
        as_of=_AS_OF,
        scope=_scope(),
        policy_rule="coverage-choice/1",
        state_probabilities={"high": 0.5, "low": 0.5},
        group_loss_ceilings={"all": 10},
        alternatives={
            "act": MeasurementAlternative(
                kind="act_now",
                legal_status="permitted",
                loss_by_state_and_group={"high": {"all": 0}, "low": {"all": 4}},
            ),
            "status_quo": MeasurementAlternative(
                kind="status_quo",
                legal_status="permitted",
                loss_by_state_and_group={"high": {"all": 3}, "low": {"all": 0}},
            ),
            "contingent": MeasurementAlternative(
                kind="contingent",
                legal_status="permitted",
                loss_by_state_and_group={"high": {"all": 5}, "low": {"all": 5}},
            ),
            "trial": MeasurementAlternative(
                kind="reversible_trial",
                legal_status="permitted",
                loss_by_state_and_group={"high": {"all": 5}, "low": {"all": 5}},
            ),
            "wait": MeasurementAlternative(
                kind="wait",
                legal_status="permitted",
                loss_by_state_and_group={"high": {"all": 5}, "low": {"all": 5}},
            ),
        },
        objectives={
            "decision_loss": MeasurementObjective(loss_unit="loss points", group_weights={"all": 1})
        },
        current_evidence=(),
    )


def _source(store: FileSystemCAS, name: str) -> Any:
    return store.put_json(
        {"measurement": name},
        PutOptions(kind="fabric.measurement_source", media_type="application/json"),
        return_selected_profile=True,
    )


def _persist_measurement(
    store: FileSystemCAS,
    *,
    report: VOIRunReport | None = None,
    run_id: str = "run:measurement",
    decision_id: str = "coverage-decision-v1",
    cost_unit: str = "loss points",
    gap: AcquisitionGap | None = None,
    bind_target: bool = True,
) -> tuple[MeasurementVOIRankingBinding, VOIRunReport]:
    target = gap or _gap()
    basis = _basis(decision_id)
    if bind_target:
        digest = MeasurementVOIRankingBinding.target_digest(
            run_id=run_id,
            gap=target,
            strategy=AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            objective_id="decision_loss",
        )
        basis = basis.model_copy(update={"acquisition_target_digest": digest})
    else:
        assert "acquisition_target_digest" not in basis.model_dump(mode="json")
    basis_ref = persist_measurement_input(store, basis)
    experiment_ref = persist_measurement_input(
        store,
        MeasurementExperiment(
            decision_id=decision_id,
            scope=_scope(),
            source=_source(store, f"source:{decision_id}"),
            source_addressee="public registry provider",
            access="feasible",
            required_precision=1,
            deliver_by=_DELIVER_BY,
            on_time_probability=0.9,
            signal_probabilities={
                "high": {"service_ready": 0.8, "service_delayed": 0.2},
                "low": {"service_ready": 0.2, "service_delayed": 0.8},
            },
        ),
    )
    cost_ref = persist_measurement_input(
        store,
        MeasurementCostBasis(
            experiment_ref=experiment_ref,
            unit=cost_unit,
            access=0.25,
            delivery_work=0,
            delay=0,
            opportunity=0,
            mitigation=0,
            cost_ceiling=1,
        ),
    )
    draft = report or VOIRunReport(
        run_id=run_id,
        total_expected_cost=0,
        calibration_status="owner_supplied_conditional_inputs",
    )
    persisted = append_measurement_decision(
        store,
        draft,
        basis_ref=basis_ref,
        experiment_ref=experiment_ref,
        cost_ref=cost_ref,
    )
    report_ref = persist_voi_run_report(store, persisted)
    return (
        MeasurementVOIRankingBinding(
            store=store,
            report_ref=report_ref,
            gap_id=target.gap_id,
            strategy=AcquisitionStrategy.ACADEMIC_RETRIEVAL,
            objective_id="decision_loss",
        ),
        persisted,
    )


def _persist_bound_measurement(
    store: FileSystemCAS,
    *,
    basis: MeasurementDecisionBasis,
    experiment: MeasurementExperiment,
    total_cost: float,
    run_id: str,
    gap: AcquisitionGap,
    objective_id: str = "decision_loss",
) -> MeasurementVOIRankingBinding:
    strategy = AcquisitionStrategy.ACADEMIC_RETRIEVAL
    target_digest = MeasurementVOIRankingBinding.target_digest(
        run_id=run_id,
        gap=gap,
        strategy=strategy,
        objective_id=objective_id,
    )
    bound_basis = basis.model_copy(update={"acquisition_target_digest": target_digest})
    basis_ref = persist_measurement_input(store, bound_basis)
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
    draft = VOIRunReport(
        run_id=run_id,
        total_expected_cost=0,
        calibration_status="owner_supplied_conditional_inputs",
    )
    persisted = append_measurement_decision(
        store,
        draft,
        basis_ref=basis_ref,
        experiment_ref=experiment_ref,
        cost_ref=cost_ref,
    )
    report_ref = persist_voi_run_report(store, persisted)
    return MeasurementVOIRankingBinding(
        store=store,
        report_ref=report_ref,
        gap_id=gap.gap_id,
        strategy=strategy,
        objective_id=objective_id,
    )


def _portfolio_source(store: FileSystemCAS, components: dict[str, Any]) -> Any:
    return store.put_json(
        {"components": sorted(components)},
        PutOptions(
            kind="scientist.measurement_portfolio_source",
            media_type="application/json",
            inputs=[
                input_ref_from_artifact_ref(components[name], role=f"component:{name}")
                for name in sorted(components)
            ],
        ),
        return_selected_profile=True,
    )


def _gap(gap_id: str = "gap:measurement") -> AcquisitionGap:
    return AcquisitionGap(
        gap_id=gap_id,
        gap_type=AcquisitionGapType.ACADEMIC_SCHOLAR_SUPPORT,
        claim_ref="claim:coverage",
        authority_level=AuthorityLevel.RESEARCH,
    )


def _ranked_record(
    binding: MeasurementVOIRankingBinding,
    *,
    gap: AcquisitionGap | None = None,
    run_id: str = "run:measurement",
    at: datetime = _AS_OF + timedelta(days=1),
) -> Any:
    report = plan_evidence_acquisition(
        run_id=run_id,
        gaps=[gap or _gap()],
        measurement_voi_binding=binding,
        generated_at=at,
    )
    return report.acquisition_records[0]


def _assert_unranked(record: Any) -> None:
    assert all(
        row.voi_decision_ref is None
        and row.voi_expected_value is None
        and row.voi_expected_cost is None
        for row in record.strategy_records
    )


def _reopened_measurement_projection(
    store: FileSystemCAS,
    binding: MeasurementVOIRankingBinding,
) -> Any:
    """Read the decision again from its persisted report and exact input roles."""
    reopened_store = FileSystemCAS.open_existing_read_only(store.root)
    report = load_voi_run_report(reopened_store, binding.report_ref)
    (record,) = tuple(
        row for row in report.decisions if row.decision_type is VOIDecisionType.MEASUREMENT
    )
    role_by_kind = {
        MeasurementDecisionBasis.ARTIFACT_KIND: MEASUREMENT_BASIS_REF,
        MeasurementExperiment.ARTIFACT_KIND: MEASUREMENT_EXPERIMENT_REF,
        MeasurementCostBasis.ARTIFACT_KIND: MEASUREMENT_COST_REF,
    }
    assert len(record.input_refs) == len(role_by_kind)
    selected_inputs = {
        role_by_kind[ref.kind]: ref for ref in record.input_refs if ref.kind in role_by_kind
    }
    assert set(selected_inputs) == {
        MEASUREMENT_BASIS_REF,
        MEASUREMENT_EXPERIMENT_REF,
        MEASUREMENT_COST_REF,
    }
    return read_measurement_decision(
        reopened_store,
        report,
        report_ref=binding.report_ref,
        run_id=report.run_id,
        selected_inputs=selected_inputs,
    )


def test_planner_ranks_only_reopened_cas_measurement_for_exact_gap_and_objective(
    store: FileSystemCAS,
) -> None:
    binding, _ = _persist_measurement(store)

    record = _ranked_record(binding)

    measured = next(row for row in record.strategy_records if row.strategy == "academic_retrieval")
    assert measured.voi_expected_value == pytest.approx(0.47)
    assert measured.voi_expected_cost == pytest.approx(0.25)
    assert measured.voi_value_unit == "loss points"
    assert measured.voi_decision_ref is not None
    assert record.voi_ranking_ref == str(binding.report_ref.artifact_id)


def test_stale_mixed_and_counterfeit_reports_do_not_rank(store: FileSystemCAS) -> None:
    binding, report = _persist_measurement(store)
    _assert_unranked(_ranked_record(binding, at=_DELIVER_BY))

    _second_binding, mixed = _persist_measurement(
        store,
        report=report,
        decision_id="second-coverage-decision-v1",
    )
    mixed_ref = persist_voi_run_report(store, mixed)
    mixed_binding = binding.__class__(
        store=store,
        report_ref=mixed_ref,
        gap_id=binding.gap_id,
        strategy=binding.strategy,
        objective_id=binding.objective_id,
    )
    _assert_unranked(_ranked_record(mixed_binding))

    loaded = load_voi_run_report(store, binding.report_ref)
    (measurement,) = loaded.decisions
    projection = dict(measurement.metadata["measurement_voi"])
    objective = dict(projection["objectives"][0])
    objective["net_value"] = 999
    projection["objectives"] = [objective]
    counterfeit = loaded.model_copy(
        update={
            "decisions": [
                measurement.model_copy(update={"metadata": {"measurement_voi": projection}})
            ]
        }
    )
    counterfeit_ref = persist_voi_run_report(store, counterfeit)
    counterfeit_binding = binding.__class__(
        store=store,
        report_ref=counterfeit_ref,
        gap_id=binding.gap_id,
        strategy=binding.strategy,
        objective_id=binding.objective_id,
    )
    _assert_unranked(_ranked_record(counterfeit_binding))


def test_run_objective_gap_and_units_must_match(store: FileSystemCAS) -> None:
    binding, _ = _persist_measurement(store)

    _assert_unranked(_ranked_record(binding, run_id="run:other"))
    _assert_unranked(_ranked_record(binding, gap=_gap("gap:other")))
    retargeted = _gap().model_copy(update={"claim_ref": "claim:unrelated"})
    _assert_unranked(_ranked_record(binding, gap=retargeted))
    historical, _ = _persist_measurement(store, bind_target=False)
    _assert_unranked(_ranked_record(historical))
    missing_objective = binding.__class__(
        store=store,
        report_ref=binding.report_ref,
        gap_id=binding.gap_id,
        strategy=binding.strategy,
        objective_id="unbound-objective",
    )
    _assert_unranked(_ranked_record(missing_objective))

    incomparable, _ = _persist_measurement(store, cost_unit="USD")
    _assert_unranked(_ranked_record(incomparable))


def test_measurement_selection_rejects_wildcard_and_ineligible_strategy(
    store: FileSystemCAS,
) -> None:
    binding, _ = _persist_measurement(store)
    with pytest.raises(ValueError, match="measurement_voi_gap_binding_must_be_exact"):
        binding.__class__(
            store=store,
            report_ref=binding.report_ref,
            gap_id="*",
            strategy=binding.strategy,
            objective_id=binding.objective_id,
        )

    ineligible = binding.__class__(
        store=store,
        report_ref=binding.report_ref,
        gap_id=binding.gap_id,
        strategy=AcquisitionStrategy.CLOSEOUT_BLOCK,
        objective_id=binding.objective_id,
    )
    _assert_unranked(_ranked_record(ineligible))


def test_inline_measurement_projection_is_ignored_and_ordinary_ranking_remains() -> None:
    forged = {
        "authority": "recommendation_only",
        "status": "available",
        "objectives": [
            {
                "objective": "decision_loss",
                "loss_unit": "loss points",
                "net_value": 999,
                "next_action": "request_measurement",
                "request": {"source": {"artifact_id": "sha256:" + "1" * 64}},
            }
        ],
        "cost_basis": {"total": 0},
    }
    measurement = VOIDecisionRecord(
        decision_id="counterfeit-measurement",
        run_id="run:measurement",
        decision_type=VOIDecisionType.MEASUREMENT,
        recommended_action="request_measurement",
        expected_value=0,
        expected_cost=0,
        expected_risk_reduction=0,
        explanation="Inline projection is not ranking evidence.",
        metadata={
            **acquisition_voi_metadata(
                requirement_gap_id="gap:measurement",
                acquisition_strategy="academic_retrieval",
            ),
            "measurement_voi": forged,
        },
    )
    generic = VOIDecisionRecord(
        decision_id="ordinary-source-ranking",
        run_id="run:measurement",
        decision_type=VOIDecisionType.SOURCE_VERIFICATION,
        recommended_action="academic_retrieval",
        expected_value=0.1,
        expected_cost=0,
        expected_risk_reduction=0,
        explanation="Ordinary decision remains usable on the existing path.",
        metadata=acquisition_voi_metadata(
            requirement_gap_id="gap:measurement",
            acquisition_strategy="academic_retrieval",
        ),
    )
    report = VOIRunReport(
        run_id="run:measurement",
        decisions=[measurement, generic],
        total_expected_cost=0,
        calibration_status="shadow",
    )

    (ordinary,) = _ranked_voi_by_gap(report)["gap:measurement"]

    assert ordinary.decision_ref == "ordinary-source-ranking"
    assert ordinary.expected_value == 0.1


def test_producer_pipeline_reopens_binding_through_its_existing_voi_input(
    store: FileSystemCAS,
) -> None:
    run_id = "run:producer-pipeline-measurement"
    requirement_id = "data-requirement:coverage"
    spec = DataRequirementSpec(
        requirement_id=requirement_id,
        claim_id="claim:coverage",
        required_data_families=("coverage_series",),
        scope=DataRequirementScope(
            population="eligible households",
            geography="national",
            time="annual",
            time_role="observation_time",
        ),
        recency_horizon="P30D",
        lineage_strictness="strict",
        quality_minima=DataQualityMinimums(min_quality_score=0.8, min_completeness=0.9),
        missingness_tolerance=0.09,
        transformation_tolerance="none",
        admissibility_predicates=("source_family_matches_compiled_requirement",),
        mandatory_facets=("source_contract_ref",),
        concept_spine_refs=("concept:coverage",),
        authority_profile_refs=("research",),
    )

    (compiled,) = requirement_gaps_from_compiled_specs(data_requirement_specs=(spec,))
    binding, _ = _persist_measurement(store, run_id=run_id, gap=compiled.to_acquisition_gap())
    result = _requirement_gap_acquisition_report(
        run_id=run_id,
        data_requirement_specs=(spec,),
        legal_authority_requirement_specs=(),
        method_validity_requirement_specs=(),
        scholar_support_requirement_specs=(),
        participation_provenance_requirement_specs=(),
        voi_report=binding,
    )

    [record] = result["acquisition_records"]
    measurement = next(
        row for row in record["strategy_records"] if row["strategy"] == "academic_retrieval"
    )
    assert measurement["voi_expected_value"] == pytest.approx(0.47)
    assert record["voi_ranking_ref"] == str(binding.report_ref.artifact_id)

    changed_scope = spec.scope.model_copy(update={"population": "all households"})
    changed = spec.model_copy(update={"scope": changed_scope})
    (revised,) = requirement_gaps_from_compiled_specs(data_requirement_specs=(changed,))
    revised_gap = revised.to_acquisition_gap()
    assert revised_gap.gap_id == binding.gap_id
    assert revised_gap.claim_ref == compiled.claim_ref
    _assert_unranked(_ranked_record(binding, gap=revised_gap, run_id=run_id))


def test_planner_reopens_joint_measurement_only_when_the_pair_changes_the_choice(
    store: FileSystemCAS,
) -> None:
    run_id = "run:measurement-pair"
    gap = _gap("gap:measurement-pair")
    basis = _basis("decision:measurement-pair")
    components = {
        "first": _source(store, "pair-first"),
        "second": _source(store, "pair-second"),
    }
    signal_components = {
        "00": {"first": "0", "second": "0"},
        "11": {"first": "1", "second": "1"},
        "01": {"first": "0", "second": "1"},
        "10": {"first": "1", "second": "0"},
    }
    experiment = MeasurementExperiment(
        decision_id=basis.decision_id,
        scope=_scope(),
        source=_portfolio_source(store, components),
        source_addressee="teaching portfolio source",
        access="feasible",
        required_precision=1,
        deliver_by=_DELIVER_BY,
        on_time_probability=1,
        signal_probabilities={
            "high": {"00": 0.5, "11": 0.5, "01": 0, "10": 0},
            "low": {"00": 0, "11": 0, "01": 0.5, "10": 0.5},
        },
        component_sources=components,
        component_scopes={name: _scope() for name in components},
        signal_components=signal_components,
    )
    binding = _persist_bound_measurement(
        store,
        basis=basis,
        experiment=experiment,
        total_cost=1.25,
        run_id=run_id,
        gap=gap,
    )

    record = _ranked_record(binding, gap=gap, run_id=run_id)
    measured = next(row for row in record.strategy_records if row.strategy == "academic_retrieval")

    assert measured.voi_expected_value == pytest.approx(0.25)
    assert measured.voi_expected_cost == pytest.approx(1.25)
    (retained,) = load_voi_run_report(store, binding.report_ref).decisions
    assert measured.voi_decision_ref == f"{retained.decision_id}:decision_loss"
    assert record.voi_ranking_ref == str(binding.report_ref.artifact_id)


def test_planner_rechecks_sequential_measurement_after_first_signal(
    store: FileSystemCAS,
) -> None:
    run_id_unresolved = "run:measurement-unresolved"
    run_id_resolved = "run:measurement-resolved"
    gap = _gap("gap:measurement-sequential")
    base = _basis("decision:measurement-sequential")
    losses = {
        "act": {"high": 0, "low": 8},
        "status_quo": {"high": 8, "low": 0},
        "contingent": {"high": 8, "low": 8},
        "trial": {"high": 8, "low": 8},
        "wait": {"high": 8, "low": 8},
    }
    base = base.model_copy(
        update={
            "alternatives": {
                name: alternative.model_copy(
                    update={
                        "loss_by_state_and_group": {
                            state: {"all": losses[name][state]} for state in ("high", "low")
                        }
                    }
                )
                for name, alternative in base.alternatives.items()
            }
        }
    )
    first_signal_law = {
        "high": {"resolved_high": 0.5, "unresolved": 0.5, "resolved_low": 0},
        "low": {"resolved_high": 0, "unresolved": 0.5, "resolved_low": 0.5},
    }
    branch_probabilities = {
        signal: sum(
            base.state_probabilities[state] * first_signal_law[state][signal]
            for state in base.state_probabilities
        )
        for signal in first_signal_law["high"]
    }
    resolved_probability = sum(
        branch_probabilities[name] for name in ("resolved_high", "resolved_low")
    )
    assert resolved_probability == pytest.approx(0.5)
    assert branch_probabilities["unresolved"] == pytest.approx(0.5)
    resolved_high_posterior = {
        state: base.state_probabilities[state]
        * first_signal_law[state]["resolved_high"]
        / branch_probabilities["resolved_high"]
        for state in base.state_probabilities
    }
    resolved_low_posterior = {
        state: base.state_probabilities[state]
        * first_signal_law[state]["resolved_low"]
        / branch_probabilities["resolved_low"]
        for state in base.state_probabilities
    }
    unresolved_posterior = {
        state: base.state_probabilities[state]
        * first_signal_law[state]["unresolved"]
        / branch_probabilities["unresolved"]
        for state in base.state_probabilities
    }
    assert resolved_high_posterior == {"high": 1, "low": 0}
    assert resolved_low_posterior == {"high": 0, "low": 1}
    assert unresolved_posterior == {"high": 0.5, "low": 0.5}
    assert min(
        sum(base.state_probabilities[state] * losses[action][state] for state in losses[action])
        for action in losses
    ) == pytest.approx(4)

    first_sources = {
        signal: store.put_json(
            {"measurement": "first-free-signal", "observed_signal": signal},
            PutOptions(kind="fabric.measurement_source", media_type="application/json"),
            return_selected_profile=True,
        )
        for signal in ("resolved_high", "unresolved", "resolved_low")
    }
    experiment = MeasurementExperiment(
        decision_id=base.decision_id,
        scope=_scope(),
        source=_source(store, "second-exact-signal"),
        source_addressee="teaching sequential source",
        access="feasible",
        required_precision=1,
        deliver_by=_DELIVER_BY,
        on_time_probability=1,
        signal_probabilities={
            "high": {"high": 1, "low": 0},
            "low": {"high": 0, "low": 1},
        },
    )
    unresolved_basis = base.model_copy(update={"current_evidence": (first_sources["unresolved"],)})
    resolved_basis = base.model_copy(
        update={
            "state_probabilities": {"high": 1, "low": 0},
            "current_evidence": (first_sources["resolved_high"],),
        }
    )
    resolved_low_basis = base.model_copy(
        update={
            "state_probabilities": {"high": 0, "low": 1},
            "current_evidence": (first_sources["resolved_low"],),
        }
    )
    unresolved_binding = _persist_bound_measurement(
        store,
        basis=unresolved_basis,
        experiment=experiment,
        total_cost=1,
        run_id=run_id_unresolved,
        gap=gap,
    )
    resolved_binding = _persist_bound_measurement(
        store,
        basis=resolved_basis,
        experiment=experiment,
        total_cost=1,
        run_id=run_id_resolved,
        gap=gap,
    )
    resolved_low_binding = _persist_bound_measurement(
        store,
        basis=resolved_low_basis,
        experiment=experiment,
        total_cost=1,
        run_id=run_id_resolved + ":low",
        gap=gap,
    )

    unresolved = _ranked_record(unresolved_binding, gap=gap, run_id=run_id_unresolved)
    resolved = _ranked_record(resolved_binding, gap=gap, run_id=run_id_resolved)
    resolved_low = _ranked_record(resolved_low_binding, gap=gap, run_id=run_id_resolved + ":low")
    second_measurement = next(
        row for row in unresolved.strategy_records if row.strategy == "academic_retrieval"
    )

    assert second_measurement.voi_expected_value == pytest.approx(3)
    unresolved_projection = _reopened_measurement_projection(store, unresolved_binding)
    assert unresolved_projection is not None
    assert unresolved_projection.authority == "recommendation_only"
    (unresolved_objective,) = unresolved_projection.objectives
    assert unresolved_objective.current_options == ("act", "status_quo")
    assert unresolved_objective.next_action == "request_measurement"
    assert unresolved_objective.request is not None
    assert unresolved_objective.request.source == experiment.source
    assert {row.signal: row.options for row in unresolved_objective.request.changes} == {
        "high": ("act",),
        "low": ("status_quo",),
    }

    mandatory_second_spend = second_measurement.voi_expected_cost
    assert mandatory_second_spend == pytest.approx(1)
    _assert_unranked(resolved)
    _assert_unranked(resolved_low)
    for resolved_binding_after_signal, expected_action in (
        (resolved_binding, ("act",)),
        (resolved_low_binding, ("status_quo",)),
    ):
        projection = _reopened_measurement_projection(store, resolved_binding_after_signal)
        assert projection is not None
        (objective,) = projection.objectives
        assert objective.current_options == expected_action
        assert objective.next_action == "continue_current"
        assert objective.request is None
    adaptive_second_spend = (
        branch_probabilities["unresolved"] * second_measurement.voi_expected_cost
    )
    assert adaptive_second_spend == pytest.approx(0.5)
    assert adaptive_second_spend < mandatory_second_spend
    assert second_measurement.voi_expected_cost == pytest.approx(1)


def test_planner_does_not_rank_refused_or_already_available_measurements(
    store: FileSystemCAS,
) -> None:
    gap = _gap("gap:measurement-availability")
    source = _source(store, "already-available-measurement")
    basis = _basis("decision:measurement-availability").model_copy(
        update={"current_evidence": (source,)}
    )
    available_experiment = MeasurementExperiment(
        decision_id=basis.decision_id,
        scope=_scope(),
        source=source,
        source_addressee="already admitted source",
        access="feasible",
        required_precision=1,
        deliver_by=_DELIVER_BY,
        on_time_probability=1,
        signal_probabilities={
            "high": {"ready": 1, "delayed": 0},
            "low": {"ready": 0, "delayed": 1},
        },
    )
    available_binding = _persist_bound_measurement(
        store,
        basis=basis,
        experiment=available_experiment,
        total_cost=1,
        run_id="run:measurement-available",
        gap=gap,
    )
    _assert_unranked(_ranked_record(available_binding, gap=gap, run_id="run:measurement-available"))

    refused_basis = _basis("decision:measurement-refused")
    refused_experiment = available_experiment.model_copy(
        update={
            "decision_id": refused_basis.decision_id,
            "source": _source(store, "refused-measurement"),
            "source_addressee": "source that declined access",
            "access": "denied",
        }
    )
    refused_binding = _persist_bound_measurement(
        store,
        basis=refused_basis,
        experiment=refused_experiment,
        total_cost=1,
        run_id="run:measurement-refused",
        gap=gap,
    )
    _assert_unranked(_ranked_record(refused_binding, gap=gap, run_id="run:measurement-refused"))
