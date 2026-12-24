from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.runtime.quality.acquisition_planner import (
    AcquisitionGap,
    AcquisitionGapType,
    AcquisitionStrategy,
    AuthorityLevel,
    MeasurementVOIRankingBinding,
)
from polisyos.scientist.methods.autotune.models import (
    BenchmarkEvaluation,
    BenchmarkSplit,
    persist_benchmark_evaluation,
)
from polisyos.scientist.methods.search.measurement_voi import (
    MEASUREMENT_BASIS_REF,
    MEASUREMENT_COST_REF,
    MEASUREMENT_EXPERIMENT_REF,
    MEASUREMENT_LIMITATION,
    MeasurementAlternative,
    MeasurementCostBasis,
    MeasurementDecisionBasis,
    MeasurementExperiment,
    MeasurementObjective,
    MeasurementScope,
    append_measurement_decision,
    persist_measurement_input,
)
from polisyos.scientist.methods.search.promotion_evidence import (
    PromotionEvidenceBundle,
    persist_promotion_evidence_bundle,
)
from polisyos.scientist.methods.search.uncertainty import UncertaintyEnvelope
from polisyos.scientist.methods.search.voi_models import VOIRunReport
from polisyos.scientist.methods.search.voi_scheduler import (
    PredictiveVOIScheduler,
    load_voi_run_report,
    persist_voi_run_report,
)
from polisyos.scientist.nodes.builtins.c6c_runtime_support import StrategicRuntimeOutput
from polisyos.scientist.nodes.builtins.decide import run_policy_blueprint_runtime as runtime
from polisyos.scientist.nodes.builtins.decide.build_decision_packet import BuildDecisionPacketNode
from polisyos.scientist.nodes.builtins.decide.policy_blueprint_runtime_engine import _RuntimeSession
from polisyos.scientist.nodes.builtins.decide.policy_blueprint_runtime_reporting import (
    finalize_runtime_session,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_DECISION_PACKET_REF,
    ARTIFACT_VOI_RUN_REPORT_REF,
    INPUT_REGISTRY_BUNDLE_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.policy_design.objectives import PolicyEvaluationVector
from polisyos.scientist.policy_design.schema import persist_policy_candidate_schema
from tests.unit.scientist.nodes.builtins.decide.test_policy_blueprint_runtime_reporting import (
    _candidate,
    _outcome,
)

_RUN_ID = "R_measurement_choice"


def _acquisition_target_digest() -> str:
    target_gap = AcquisitionGap(
        gap_id="gap:measurement-choice",
        gap_type=AcquisitionGapType.ACADEMIC_SCHOLAR_SUPPORT,
        claim_ref="claim:measurement-choice",
        authority_level=AuthorityLevel.RESEARCH,
    )
    return MeasurementVOIRankingBinding.target_digest(
        run_id=_RUN_ID,
        gap=target_gap,
        strategy=AcquisitionStrategy.ACADEMIC_RETRIEVAL,
        objective_id="equal_weight",
    )


@pytest.fixture
def basis(store: FileSystemCAS) -> MeasurementDecisionBasis:
    scope = MeasurementScope(
        measure="coverage shortfall",
        unit="percentage points",
        estimand="mean service-coverage shortfall over 30 days",
        population="eligible households",
        horizon_days=30,
        denominator={"north": 100, "south": 100},
    )
    return MeasurementDecisionBasis(
        decision_id="coverage_policy",
        decision_owner="Service coverage policy owner",
        as_of=datetime(2026, 4, 1, tzinfo=UTC),
        scope=scope,
        policy_rule="coverage-trial-policy/3",
        state_probabilities={"H": 0.5, "L": 0.5},
        group_loss_ceilings={"north": 120, "south": 120},
        alternatives={
            "A": MeasurementAlternative(
                kind="act_now",
                legal_status="permitted",
                loss_by_state_and_group={
                    "H": {"north": 10, "south": 30},
                    "L": {"north": 100, "south": 120},
                },
            ),
            "B": MeasurementAlternative(
                kind="status_quo",
                legal_status="permitted",
                loss_by_state_and_group={
                    "H": {"north": 90, "south": 70},
                    "L": {"north": 30, "south": 50},
                },
            ),
            "contingent": MeasurementAlternative(
                kind="contingent",
                legal_status="permitted",
                loss_by_state_and_group={
                    "H": {"north": 90, "south": 90},
                    "L": {"north": 90, "south": 90},
                },
            ),
            "trial": MeasurementAlternative(
                kind="reversible_trial",
                legal_status="permitted",
                loss_by_state_and_group={
                    "H": {"north": 0, "south": 125},
                    "L": {"north": 0, "south": 0},
                },
            ),
            "wait": MeasurementAlternative(
                kind="wait",
                legal_status="denied",
                loss_by_state_and_group={
                    "H": {"north": 0, "south": 0},
                    "L": {"north": 0, "south": 0},
                },
            ),
        },
        objectives={
            "equal_weight": MeasurementObjective(
                loss_unit="normalized service loss", group_weights={"north": 0.5, "south": 0.5}
            )
        },
        current_evidence=(_source(store, "current-cohort"),),
        acquisition_target_digest=_acquisition_target_digest(),
    )


@pytest.fixture
def store(tmp_path: Path) -> FileSystemCAS:
    return FileSystemCAS(tmp_path / "cas")


@pytest.fixture
def run(store: FileSystemCAS) -> RunContext:
    registry = build_default_registry_bundle(store).bundle_ref
    run_context = RunContext.start(store=store, registry_bundle=registry, run_id=_RUN_ID)
    run_context.run_manifest = run_context.run_manifest.model_copy(
        update={"started_at": datetime(2026, 4, 1, tzinfo=UTC)}
    )
    return run_context


@pytest.fixture
def experiment(store: FileSystemCAS, basis: MeasurementDecisionBasis) -> MeasurementExperiment:
    return MeasurementExperiment(
        decision_id=basis.decision_id,
        scope=basis.scope,
        source=_source(store, "independent-panel"),
        source_addressee="Panel measurement owner",
        access="feasible",
        required_precision=2.5,
        deliver_by=datetime(2026, 4, 10, tzinfo=UTC),
        on_time_probability=1,
        signal_probabilities={"H": {"+": 0.8, "-": 0.2}, "L": {"+": 0.2, "-": 0.8}},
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


def _version_inputs(
    store: FileSystemCAS,
    basis: MeasurementDecisionBasis,
    experiment: MeasurementExperiment,
    *,
    with_price: bool = True,
    price_unit: str = "normalized service loss",
) -> dict[str, ArtifactRef]:
    experiment_ref = persist_measurement_input(store, experiment)
    inputs = {
        MEASUREMENT_BASIS_REF: persist_measurement_input(store, basis),
        MEASUREMENT_EXPERIMENT_REF: experiment_ref,
    }
    if with_price:
        inputs[MEASUREMENT_COST_REF] = persist_measurement_input(
            store,
            MeasurementCostBasis(
                experiment_ref=experiment_ref,
                unit=price_unit,
                access=8,
                delivery_work=3,
                delay=4,
                opportunity=1,
                mitigation=0,
                cost_ceiling=16,
            ),
        )
    return inputs


def _produce(store: FileSystemCAS, inputs: dict[str, ArtifactRef]) -> ArtifactRef:
    report = append_measurement_decision(
        store,
        VOIRunReport(run_id=_RUN_ID, total_expected_cost=0, calibration_status="shadow"),
        basis_ref=inputs.get(MEASUREMENT_BASIS_REF),
        experiment_ref=inputs.get(MEASUREMENT_EXPERIMENT_REF),
        cost_ref=inputs.get(MEASUREMENT_COST_REF),
    )
    report_ref = persist_voi_run_report(store, report)
    assert load_voi_run_report(store, report_ref) == report
    manifest = store.get_manifest(report_ref)
    assert [edge.manifest_profile_sha256 for edge in manifest.inputs] == [
        selected.manifest_profile_sha256 for selected in inputs.values()
    ]
    return report_ref


def _reopen(
    store: FileSystemCAS,
    run: RunContext,
    inputs: dict[str, ArtifactRef],
    report_ref: ArtifactRef,
    *,
    evaluated_at: datetime | None = None,
) -> dict[str, Any]:
    if evaluated_at is not None:
        run.run_manifest = run.run_manifest.model_copy(update={"started_at": evaluated_at})
    ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger(__name__))
    state = ExperimentState(
        run_id=_RUN_ID,
        inputs={INPUT_REGISTRY_BUNDLE_REF: run.run_manifest.registry_bundle},
        artifacts_index={**inputs, ARTIFACT_VOI_RUN_REPORT_REF: report_ref},
    )
    outcome = BuildDecisionPacketNode().execute(ctx, state)
    packet = load_core_json_artifact(
        store, outcome.state.artifacts_index[ARTIFACT_DECISION_PACKET_REF]
    )
    return packet["voi"]["measurement"]


def test_blueprint_finalizer_projects_measurement_through_the_stock_packet(
    store: FileSystemCAS,
    run: RunContext,
    basis: MeasurementDecisionBasis,
    experiment: MeasurementExperiment,
) -> None:
    inputs = _version_inputs(store, basis, experiment)
    ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger(__name__))
    state = ExperimentState(
        run_id=_RUN_ID,
        inputs={INPUT_REGISTRY_BUNDLE_REF: run.run_manifest.registry_bundle},
        artifacts_index=inputs,
    )
    candidate = _candidate()
    candidate_ref = persist_policy_candidate_schema(store, candidate)
    selection_ref = persist_benchmark_evaluation(
        store,
        BenchmarkEvaluation(
            loop_id="loop_measurement_voi",
            suite_id="bounded_reporting_case",
            candidate_ref=candidate_ref,
            runtime_split_type=BenchmarkSplit.SELECTION,
            selection_metrics={"policy_value": 0.2},
        ),
    )
    evidence = PromotionEvidenceBundle(
        run_id=_RUN_ID,
        produced_by_run_id=_RUN_ID,
        candidate_ref=candidate_ref,
        selection_evaluation_ref=selection_ref,
    )
    session = _RuntimeSession(
        ctx=ctx,
        state=state,
        owner=runtime,
        runtime_request=None,
        candidate=candidate,
        candidate_ref=candidate_ref,
        uncertainty_envelope=UncertaintyEnvelope.unknown(source="bounded reporting case"),
        governance_report=None,
        causal_report=None,
        distributional_report=None,
        cross_graph_profile=None,
        evidence_sources=None,
        runtime_source_statuses={},
        simulation_metrics={},
        ambiguity_certificate=None,
        ambiguity_certificate_ref=None,
        runtime_backend=object(),
        input_signature="measurement_voi_reporting_case",
        selection_artifact=SimpleNamespace(
            provenance=SimpleNamespace(
                backend_kind="local", promotable_source=False, degradation_mode="normal"
            )
        ),
        selection_vector=PolicyEvaluationVector(candidate_id=candidate.candidate_id),
        selection_ref=selection_ref,
        strategic_output=StrategicRuntimeOutput(),
        evidence_bundle=evidence,
        evidence_ref=persist_promotion_evidence_bundle(store, evidence),
        predictive_voi=PredictiveVOIScheduler(stage_costs={}),
        outcome=_outcome(objective_value=0.2, feedback={}),
    )
    final = finalize_runtime_session(session)
    assert final.status == "ok"
    fresh = BuildDecisionPacketNode().execute(ctx, final.state)
    packet_ref = fresh.state.artifacts_index[ARTIFACT_DECISION_PACKET_REF]
    packet = load_core_json_artifact(store, packet_ref)
    assert packet["voi"]["measurement"]["objectives"][0]["request"]["changes"][0]["options"] == [
        "A"
    ]
    assert packet["voi"]["measurement"]["authority"] == "recommendation_only"


def test_fresh_decision_packet_reproduces_net_value_and_consumes_request(
    store: FileSystemCAS,
    run: RunContext,
    basis: MeasurementDecisionBasis,
    experiment: MeasurementExperiment,
) -> None:
    inputs = _version_inputs(store, basis, experiment)
    view = _reopen(store, run, inputs, _produce(store, inputs))
    assert view["authority"] == "recommendation_only"
    assert view["status"] == "available"
    assert set(view["alternative_kinds"].values()) == {
        "act_now",
        "contingent",
        "reversible_trial",
        "wait",
        "status_quo",
    }
    assert view["exclusions"] == {"trial": "affected_group_loss_ceiling", "wait": "legal_denied"}
    (row,) = view["objectives"]
    assert row["current_options"] == ["B"]
    assert row["current_risks"] == {"A": 65, "B": 60, "contingent": 90}
    prior_risk = 60
    perfect_risk = (20 + 40) / 2
    observed_risk = (0.8 * 20 + 0.2 * 110 + 0.2 * 80 + 0.8 * 40) / 2
    assert row["evpi"] == pytest.approx(prior_risk - perfect_risk)
    assert row["gross_evsi"] == pytest.approx(prior_risk - observed_risk)
    assert row["net_value"] == pytest.approx(prior_risk - observed_risk - (8 + 3 + 4 + 1))
    assert row["next_action"] == "request_measurement"
    assert row["next_addressee"] == "Panel measurement owner"
    request = row["request"]
    assert request["lane"] == "L05.04"
    assert request["acquisition_target_digest"] == basis.acquisition_target_digest
    assert request["reason_code"] == "positive_net_value_decision_changing_signal"
    assert basis.scope is not None
    assert request["scope"] == basis.scope.model_dump(mode="json")
    assert request["required_precision"] == 2.5
    assert request["deadline"] == "2026-04-10T00:00:00Z"
    assert request["cost_ceiling"] == 16
    assert request["source"] == experiment.source.model_dump(mode="json")
    assert request["addressee"] == "Panel measurement owner"
    assert request["changes"] == [{"signal": "+", "probability": 0.5, "options": ["A"], "risk": 38}]


def test_packet_removes_measurement_request_when_run_starts_at_its_deadline(
    store: FileSystemCAS,
    run: RunContext,
    basis: MeasurementDecisionBasis,
    experiment: MeasurementExperiment,
) -> None:
    inputs = _version_inputs(store, basis, experiment)
    report_ref = _produce(store, inputs)

    before_deadline = _reopen(store, run, inputs, report_ref)
    assert before_deadline["status"] == "available"
    assert before_deadline["objectives"][0]["request"] is not None

    at_deadline = _reopen(store, run, inputs, report_ref, evaluated_at=experiment.deliver_by)
    (row,) = at_deadline["objectives"]
    assert at_deadline["status"] == "limited"
    assert at_deadline["reasons"] == ["measurement_deadline_expired"]
    assert row["next_action"] == "continue_current"
    assert row["limitation"] == "measurement_deadline_expired"
    assert row["request"] is None


def test_packet_recomputes_when_policy_rule_version_changes(
    store: FileSystemCAS,
    run: RunContext,
    basis: MeasurementDecisionBasis,
    experiment: MeasurementExperiment,
) -> None:
    inputs = _version_inputs(store, basis, experiment)
    report_ref = _produce(store, inputs)
    versioned_basis = basis.model_copy(update={"policy_rule": "coverage-trial-policy/4"})
    inputs[MEASUREMENT_BASIS_REF] = persist_measurement_input(store, versioned_basis)

    view = _reopen(store, run, inputs, report_ref)
    (row,) = view["objectives"]
    assert view["status"] == "limited"
    assert view["policy_rule"] == "coverage-trial-policy/4"
    assert "measurement_voi_record_or_inputs_changed" in view["reasons"]
    assert row["request"] is None
    assert row["next_action"] == "continue_current"


def test_packet_readback_preserves_unbound_advisory_without_promoting_it(
    store: FileSystemCAS,
    run: RunContext,
    basis: MeasurementDecisionBasis,
    experiment: MeasurementExperiment,
) -> None:
    unbound_basis = basis.model_copy(update={"acquisition_target_digest": None})
    inputs = _version_inputs(store, unbound_basis, experiment)

    view = _reopen(store, run, inputs, _produce(store, inputs))

    assert view["status"] == "available"
    (row,) = view["objectives"]
    assert row["gross_evsi"] == pytest.approx(17)
    assert row["net_value"] == pytest.approx(1)
    assert row["request"] is not None
    assert "acquisition_target_digest" not in row["request"]
    assert row["next_action"] == "request_measurement"
    assert row["limitation"] is None


@pytest.mark.parametrize(
    ("variant", "gross_evsi", "net", "reason"),
    [
        ("late", 17, -0.7, None),
        ("less-reliable", 13.75, -2.25, None),
        ("uninformative", 0, -16, None),
        ("denied", 17, None, "measurement_access_denied"),
        ("missing-time", 17, None, "arrival_law_unestablished"),
        ("missing-cost", 17, None, "measurement_cost_unestablished"),
        ("incomparable-cost", 17, None, "cost_and_objective_incomparable"),
        ("reissue", None, None, "measurement_source_already_counted"),
        ("denominator", None, None, "measure_estimand_horizon_or_denominator_changed"),
        ("missing-scope", None, None, "measure_population_or_horizon_missing"),
        ("missing-effect", None, None, "expected_signal_effect_unestablished"),
        ("intervals", None, None, "interval_signal_law_requires_a_supported_decision_rule"),
    ],
)
def test_selected_input_changes_currently_useful_result(
    store: FileSystemCAS,
    run: RunContext,
    basis: MeasurementDecisionBasis,
    experiment: MeasurementExperiment,
    variant: str,
    gross_evsi: float | None,
    net: float | None,
    reason: str | None,
) -> None:
    match variant:
        case "late":
            experiment = experiment.model_copy(update={"on_time_probability": 0.9})
        case "less-reliable":
            experiment = experiment.model_copy(
                update={
                    "signal_probabilities": {
                        "H": {"+": 0.75, "-": 0.25},
                        "L": {"+": 0.25, "-": 0.75},
                    }
                }
            )
        case "uninformative":
            experiment = experiment.model_copy(
                update={
                    "signal_probabilities": {
                        "H": {"+": 0.51, "-": 0.49},
                        "L": {"+": 0.49, "-": 0.51},
                    }
                }
            )
        case "denied":
            experiment = experiment.model_copy(update={"access": "denied"})
        case "missing-time":
            experiment = experiment.model_copy(update={"on_time_probability": None})
        case "reissue":
            old = basis.current_evidence[0]
            experiment = experiment.model_copy(update={"source": _source(store, "reissue", old)})
        case "denominator":
            assert experiment.scope is not None
            scope = experiment.scope.model_copy(update={"denominator": {"north": 60, "south": 140}})
            experiment = experiment.model_copy(update={"scope": scope})
        case "missing-scope":
            experiment = experiment.model_copy(update={"scope": None})
        case "missing-effect":
            experiment = experiment.model_copy(update={"signal_probabilities": None})
        case "intervals":
            experiment = experiment.model_copy(
                update={
                    "signal_probabilities": None,
                    "signal_probability_intervals": {
                        "H": {"+": (0.6, 0.9), "-": (0.1, 0.4)},
                        "L": {"+": (0.1, 0.4), "-": (0.6, 0.9)},
                    },
                }
            )
    inputs = _version_inputs(
        store,
        basis,
        experiment,
        with_price=variant != "missing-cost",
        price_unit="USD" if variant == "incomparable-cost" else "normalized service loss",
    )
    view = _reopen(store, run, inputs, _produce(store, inputs))
    (row,) = view["objectives"]
    assert row["gross_evsi"] == (pytest.approx(gross_evsi) if gross_evsi is not None else None)
    assert row["net_value"] == (pytest.approx(net) if net is not None else None)
    assert row["current_options"] == ["B"]
    assert row["next_action"] == "continue_current"
    assert row["next_addressee"] == "Service coverage policy owner"
    assert row["request"] is None
    if reason is not None:
        assert reason in view["reasons"]
        assert view["limitation"] == MEASUREMENT_LIMITATION


def test_reader_rejects_retained_rank_after_loss_or_report_substitution(
    store: FileSystemCAS,
    run: RunContext,
    basis: MeasurementDecisionBasis,
    experiment: MeasurementExperiment,
) -> None:
    inputs = _version_inputs(store, basis, experiment)
    report_ref = _produce(store, inputs)
    saved = load_voi_run_report(store, report_ref)
    saved.decisions[0].metadata["measurement_voi"]["objectives"][0]["net_value"] = 999
    rewritten = persist_voi_run_report(store, saved)
    reread = _reopen(store, run, inputs, rewritten)
    (row,) = reread["objectives"]
    assert row["net_value"] == pytest.approx(1)
    assert row["request"] is None
    assert reread["reasons"] == ["measurement_voi_record_or_inputs_changed"]

    weighted_basis = basis.model_copy(
        update={
            "objectives": {
                **basis.objectives,
                "northern_households": MeasurementObjective(
                    loss_unit="normalized service loss", group_weights={"north": 1, "south": 0}
                ),
            }
        }
    )
    inputs[MEASUREMENT_BASIS_REF] = persist_measurement_input(store, weighted_basis)
    reread = _reopen(store, run, inputs, report_ref)
    assert reread["reasons"] == ["measurement_voi_record_or_inputs_changed"]
    assert {row["objective"]: row["current_options"] for row in reread["objectives"]} == {
        "equal_weight": ["B"],
        "northern_households": ["A"],
    }
    assert all(row["request"] is None for row in reread["objectives"])


def test_reader_recomputes_cost_despite_preserved_ranking_markers(
    store: FileSystemCAS,
    run: RunContext,
    basis: MeasurementDecisionBasis,
    experiment: MeasurementExperiment,
) -> None:
    inputs = _version_inputs(store, basis, experiment)
    report_ref = _produce(store, inputs)
    report = load_voi_run_report(store, report_ref)
    assert report.decisions[0].recommended_action == "request_measurement"
    selected = inputs[MEASUREMENT_COST_REF]
    body = load_core_json_artifact(store, selected)
    changed_cost = MeasurementCostBasis.model_validate({**body, "delay": 9, "cost_ceiling": 20})
    inputs[MEASUREMENT_COST_REF] = persist_measurement_input(store, changed_cost)
    view = _reopen(store, run, inputs, report_ref)
    (result,) = view["objectives"]
    assert view["reasons"] == [
        "measurement_over_ceiling",
        "measurement_voi_record_or_inputs_changed",
    ]
    assert result["gross_evsi"] == pytest.approx(17)
    assert result["net_value"] == pytest.approx(-4)
    assert result["current_options"] == ["B"]
    assert result["request"] is None
