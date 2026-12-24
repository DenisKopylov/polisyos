from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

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
    MeasurementAlternative,
    MeasurementCostBasis,
    MeasurementDecisionBasis,
    MeasurementExperiment,
    MeasurementObjective,
    MeasurementScope,
    append_measurement_decision,
    persist_measurement_input,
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
