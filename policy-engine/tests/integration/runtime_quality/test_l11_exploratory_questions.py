"""Exercise commissioned O2 questions, native Scientist VOI, and task-owner stop."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Signer,
    Ed25519Verifier,
    FileSystemCAS,
    KeyPair,
    PutOptions,
)
from polisyos.runtime.quality import exploratory_monitoring as o2
from polisyos.runtime.quality.exploratory_monitoring import (
    ExploratoryHypothesis,
    ExploratoryMonitoringError,
    ExploratoryMonitoringPlan,
    ExploratoryMonitoringRequest,
    ExploratoryMonitoringTrust,
    ExploratoryOutcomeJournal,
    ExploratoryResearchCommission,
    ExploratoryResearchQuestion,
    ExploratoryResearchStop,
    MonitoringLookWindow,
    MonitoringScope,
    MonitoringSigner,
    PairedOutcome,
    execute_exploratory_monitoring,
    persist_exploratory_commission,
    persist_exploratory_outcome_journal,
    persist_exploratory_plan,
    persist_exploratory_task_stop,
    read_exploratory_monitoring,
)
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
from polisyos.scientist.methods.search.voi_models import VOIRunReport
from polisyos.scientist.methods.search.voi_scheduler import (
    load_voi_run_report,
    persist_voi_run_report,
    voi_run_report_inputs,
)

_BASE = datetime(2026, 10, 1, tzinfo=UTC)
_LOSS_UNIT = "UAH"
_QUESTION_LABEL = "Check depot service mismatch"


def _sign(store: FileSystemCAS, ref: ArtifactRef, key: KeyPair, identity: str) -> ArtifactRef:
    if store.has_signature(ref):
        verifier = Ed25519Verifier(strict_identity=True)
        verifier.load_trusted_key_pem(key.public_pem(), identity=identity)
        assert store.verify_signature(ref, verifier).ok
    else:
        store.sign_artifact(ref, Ed25519Signer(key.private_key), signer_identity=identity)
    return ref


def _source(store: FileSystemCAS, name: str) -> ArtifactRef:
    payload: dict[str, object] = {"local_fixture_source": name}
    return store.put_json(
        payload,
        PutOptions(kind="fabric.measurement_source", media_type="application/json"),
        return_selected_profile=True,
    )


def _voi_report(
    store: FileSystemCAS, question_id: str, measure: str, policy_ref: ArtifactRef
) -> ArtifactRef:
    """Build a case-specific Scientist comparison and reopen its exact native inputs."""
    population = "depots"
    decision_id = f"{question_id}-decision"
    measure_scope = MeasurementScope(
        measure=measure,
        unit="percentage points" if measure == "coverage_rate" else "hours",
        estimand=f"14-day {measure} among served depots",
        population=population,
        horizon_days=14,
        denominator={population: 40},
    )
    evidence_ref = _source(store, f"{question_id}-baseline")
    basis = MeasurementDecisionBasis(
        decision_id=decision_id,
        decision_owner="local-test-policy-owner",
        as_of=_BASE - timedelta(days=3),
        scope=measure_scope,
        policy_rule=f"{question_id}-decision-rule/v1",
        state_probabilities={"high": 0.5, "low": 0.5},
        group_loss_ceilings={population: 100},
        alternatives={
            name: MeasurementAlternative(
                kind=kind,
                legal_status="denied" if kind == "wait" else "permitted",
                loss_by_state_and_group={
                    "high": {population: high},
                    "low": {population: low},
                },
            )
            for name, kind, high, low in (
                ("act", "act_now", 0, 100),
                ("status_quo", "status_quo", 60, 20),
                ("contingent", "contingent", 90, 90),
                ("trial", "reversible_trial", 100, 100),
                ("wait", "wait", 0, 0),
            )
        },
        objectives={
            "service_loss": MeasurementObjective(
                loss_unit=_LOSS_UNIT, group_weights={population: 1}
            )
        },
        current_evidence=(evidence_ref,),
    )
    offer_ref = _source(store, f"{question_id}-measurement-source")
    experiment_ref = persist_measurement_input(
        store,
        MeasurementExperiment(
            decision_id=decision_id,
            scope=measure_scope,
            source=offer_ref,
            source_addressee="l11-local-test-recipient",
            access="feasible",
            required_precision=0.25,
            deliver_by=_BASE + timedelta(days=3),
            on_time_probability=1,
            signal_probabilities={"high": {"+": 1, "-": 0}, "low": {"+": 0, "-": 1}},
        ),
    )
    basis_ref = persist_measurement_input(store, basis)
    cost_ref = persist_measurement_input(
        store,
        MeasurementCostBasis(
            experiment_ref=experiment_ref,
            unit=_LOSS_UNIT,
            access=2.5,
            delivery_work=2,
            delay=1.5,
            opportunity=2,
            mitigation=1.5,
            cost_ceiling=10,
        ),
    )
    report = append_measurement_decision(
        store,
        VOIRunReport(
            run_id=f"{question_id}-voi-run",
            total_expected_cost=0,
            calibration_status="local_fixture_only",
        ),
        basis_ref=basis_ref,
        experiment_ref=experiment_ref,
        cost_ref=cost_ref,
    )
    report_ref = persist_voi_run_report(store, report)
    assert store.verify(report_ref).ok
    assert list(store.get_manifest(report_ref).inputs) == voi_run_report_inputs(report)
    projection = o2._selected_question_value(
        store,
        ExploratoryResearchQuestion(
            question_id=question_id,
            display_label=_QUESTION_LABEL,
            hypothesis_ids=(f"{question_id}-mechanism", f"{question_id}-rival"),
            objective_id="service_loss",
            value_of_information_ref=report_ref,
        ),
        MonitoringScope(
            policy_ref=policy_ref,
            population=population,
            measurement_system="sealed-local-v1",
        ),
    )
    assert projection["cost_basis"]["total"] == pytest.approx(9.5)
    return report_ref


def _policy(store: FileSystemCAS) -> ArtifactRef:
    return store.put_json(
        {"edition": 1, "programme": "local-depot-access"},
        PutOptions(kind="fixture.policy", media_type="application/json"),
        return_selected_profile=True,
    )


def _new_case(
    store: FileSystemCAS,
    *,
    windows_count: int = 2,
    label: str = _QUESTION_LABEL,
    changed_meaning: bool = False,
) -> tuple[
    ExploratoryMonitoringPlan,
    ArtifactRef,
    ExploratoryMonitoringTrust,
    dict[str, KeyPair],
]:
    keys = {role: KeyPair.generate() for role in ("designer", "reference", "current", "task-owner")}
    signers = {
        role: MonitoringSigner(identity=role, public_key_pem=key.public_pem().decode())
        for role, key in keys.items()
    }
    trust = ExploratoryMonitoringTrust(
        designer=signers["designer"],
        reference_holder=signers["reference"],
        current_holder=signers["current"],
        task_owner=signers["task-owner"],
    )
    policy_ref = _policy(store)
    scope = MonitoringScope(
        policy_ref=policy_ref,
        population="depots",
        measurement_system="sealed-local-v1",
    )
    windows = tuple(
        MonitoringLookWindow(
            start=_BASE + timedelta(days=index),
            end=_BASE + timedelta(days=index + 1),
        )
        for index in range(windows_count)
    )
    qids = ("coverage-gap", "queue-delay")
    hids = {
        qids[0]: ("coverage-mechanism", "coverage-seasonality"),
        qids[1]: ("queue-capacity", "queue-workforce"),
    }
    report_refs = {
        qids[0]: _voi_report(store, qids[0], "coverage_rate", policy_ref),
        qids[1]: _voi_report(store, qids[1], "queue_delay", policy_ref),
    }
    questions = tuple(
        ExploratoryResearchQuestion(
            question_id=qid,
            display_label=label,
            hypothesis_ids=hids[qid],
            objective_id="service_loss",
            value_of_information_ref=report_refs[qid],
        )
        for qid in qids
    )
    hypotheses = tuple(
        ExploratoryHypothesis(
            hypothesis_id=hypothesis_id,
            question_id=qid,
            rivals=(
                "staffing-capacity" if changed_meaning and qid == qids[0] else "calendar-pattern",
            ),
            next_observation_cost_minor=950,
            currency="UAH",
        )
        for qid in qids
        for hypothesis_id in hids[qid]
    )
    draft = ExploratoryMonitoringPlan(
        scope=scope,
        plan_id="l11-o2-research-plan" + ("-revised" if changed_meaning else ""),
        registered_at=_BASE - timedelta(days=1),
        windows=windows,
        hypotheses=hypotheses,
        research_questions=questions,
        pairs_per_hypothesis=12,
        alpha_basis_points=800,
    )
    commission = ExploratoryResearchCommission(
        commission_id="local-l11-test-assignment" + ("-revised" if changed_meaning else ""),
        plan_id=draft.plan_id,
        plan_content_sha256=o2._plan_design_digest(draft),
        scope=scope,
        question_voi_refs=report_refs,
        topic="Classify bounded local depot service deviations and price the discriminating measure.",
        recipient_identity="l11-local-test-recipient",
        allowed_data_system=scope.measurement_system,
        issued_at=_BASE - timedelta(days=2),
        deadline=_BASE + timedelta(days=windows_count + 1),
        budget_ceiling=20,
        budget_unit=_LOSS_UNIT,
    )
    commission_ref = _sign(
        store,
        persist_exploratory_commission(store, commission),
        keys["task-owner"],
        "task-owner",
    )
    plan = draft.model_copy(update={"commission_ref": commission_ref})
    plan_ref = _sign(store, persist_exploratory_plan(store, plan), keys["designer"], "designer")
    return plan, plan_ref, trust, keys


def _look_request(
    store: FileSystemCAS,
    plan: ExploratoryMonitoringPlan,
    plan_ref: ArtifactRef,
    number: int,
    keys: dict[str, KeyPair],
    *,
    omitted_pair: tuple[str, int] | None = None,
    balanced_fluctuation: bool = False,
) -> ExploratoryMonitoringRequest:
    refs = {}
    for side in ("reference", "current"):
        journal = ExploratoryOutcomeJournal(
            plan_ref=plan_ref,
            scope=plan.scope,
            side=side,
            look=number,
            window=plan.windows[number - 1],
            sealed_at=plan.windows[number - 1].end,
            measurement_revision="sealed-local-fixture-v1",
            selection_process="unchanged",
            rows=tuple(
                PairedOutcome(
                    hypothesis_id=hypothesis.hypothesis_id,
                    pair_id=f"look-{number}-{hypothesis.hypothesis_id}-{pair_index}",
                    value=(
                        int((pair_index % 2 == 0) == (side == "current"))
                        if balanced_fluctuation
                        else int(side == "current")
                    ),
                )
                for hypothesis in plan.hypotheses
                for pair_index in range(plan.pairs_per_hypothesis)
                if (hypothesis.hypothesis_id, pair_index) != omitted_pair
            ),
        )
        refs[side] = _sign(
            store,
            persist_exploratory_outcome_journal(store, journal),
            keys[side],
            side,
        )
    return ExploratoryMonitoringRequest.model_validate(
        {
            "operation": {
                "kind": "look",
                "plan_ref": plan_ref,
                "reference_ref": refs["reference"],
                "current_ref": refs["current"],
            }
        }
    )


def test_balanced_exploratory_fluctuations_open_no_candidate_or_posterior(
    tmp_path: Path,
) -> None:
    """Equal paired movement stays diagnostic across the complete registered family."""
    store = FileSystemCAS(tmp_path / "cas")
    plan, plan_ref, trust, keys = _new_case(store)
    registration_ref = execute_exploratory_monitoring(
        store,
        ExploratoryMonitoringRequest.model_validate(
            {"operation": {"kind": "register", "plan_ref": plan_ref}}
        ),
        trust=trust,
    )

    look_ref = execute_exploratory_monitoring(
        store,
        _look_request(
            store,
            plan,
            plan_ref,
            1,
            keys,
            balanced_fluctuation=True,
        ),
        trust=trust,
    )
    readback = read_exploratory_monitoring(store, look_ref, trust=trust)

    assert readback.result_ref == look_ref
    assert readback.prior_ref == registration_ref
    assert readback.planned_test_denominator == len(plan.hypotheses) * len(plan.windows) == 8
    assert readback.observed_test_denominator == len(plan.hypotheses) == 4
    assert len(readback.hypotheses) == len(plan.hypotheses)
    assert all(row.increases == row.decreases == 6 for row in readback.hypotheses)
    assert all(Fraction(row.p_value_fraction) == 1 for row in readback.hypotheses)
    assert all(not row.candidate for row in readback.hypotheses)
    assert readback.question_accounting is not None
    assert readback.question_accounting.candidate_occurrences == 0
    assert readback.hypothesis_ledger is None
    assert readback.hypothesis_ledger_ref is None
    assert readback.cumulative_candidates == 0


def test_o2_cas_consumer_refuses_a_missing_preregistered_pair_denominator(
    tmp_path: Path,
) -> None:
    """A matched pair cannot disappear from both signed sides and retain a valid look."""
    store = FileSystemCAS(tmp_path / "cas")
    plan, plan_ref, trust, keys = _new_case(store)
    registration = execute_exploratory_monitoring(
        store,
        ExploratoryMonitoringRequest.model_validate(
            {"operation": {"kind": "register", "plan_ref": plan_ref}}
        ),
        trust=trust,
    )
    request = _look_request(
        store,
        plan,
        plan_ref,
        1,
        keys,
        omitted_pair=("coverage-mechanism", 0),
    )

    with pytest.raises(
        ExploratoryMonitoringError, match="monitoring_incomplete_preregistered_denominator"
    ):
        execute_exploratory_monitoring(store, request, trust=trust)

    retained = read_exploratory_monitoring(store, registration, trust=trust)
    assert retained.look == 0
    assert retained.planned_test_denominator == 8
    assert retained.observed_test_denominator == 0
    assert retained.remaining_looks == 2
    assert retained.hypothesis_ledger_ref is None
    assert retained.cumulative_candidates == 0


def test_native_cli_emits_voi_bound_deduplicated_o2_questions(tmp_path: Path) -> None:
    """Two local questions use fresh native VOI, one bounded cost, and a full denominator."""
    store = FileSystemCAS(tmp_path / "cas")
    plan, plan_ref, trust, keys = _new_case(store)
    trust_path = tmp_path / "trust.json"
    trust_path.write_text(trust.model_dump_json(), encoding="utf-8")

    registration_path = tmp_path / "register.json"
    registration_path.write_text(
        ExploratoryMonitoringRequest.model_validate(
            {"operation": {"kind": "register", "plan_ref": plan_ref}}
        ).model_dump_json(),
        encoding="utf-8",
    )
    registered = _native_cli(store.root, trust_path, "--request", registration_path)
    assert registered["question_accounting"]["planned_opportunities"] == 4
    assert registered["question_accounting"]["observed_opportunities"] == 0

    selected_reads = []
    for number in (1, 2):
        request_path = tmp_path / f"look-{number}.json"
        request_path.write_text(
            _look_request(store, plan, plan_ref, number, keys).model_dump_json(),
            encoding="utf-8",
        )
        selected = _native_cli(store.root, trust_path, "--request", request_path)
        selected_ref = ArtifactRef.model_validate(selected["result_ref"])
        selected_reads.append((selected_ref, selected))
        fresh = _native_cli(
            store.root, trust_path, "--read", _write_ref(tmp_path, selected_ref, number)
        )
        assert fresh == selected

    latest_ref, latest = selected_reads[-1]
    assert latest["planned_test_denominator"] == 8
    assert latest["observed_test_denominator"] == 8
    assert latest["remaining_looks"] == 0
    assert latest["question_accounting"] == {
        "planned_opportunities": 4,
        "observed_opportunities": 4,
        "candidate_occurrences": 4,
        "unique_candidate_questions": 2,
        "deduplicated_occurrences": 2,
    }
    ledger = latest["hypothesis_ledger"]
    assert isinstance(ledger, dict)
    entries = ledger["entries"]
    assert len(entries) == 2
    assert len({entry["candidate_id"] for entry in entries}) == 2
    assert {entry["content"]["research_question"]["display_label"] for entry in entries} == {
        _QUESTION_LABEL
    }
    assert {entry["content"]["research_question"]["question_id"] for entry in entries} == {
        "coverage-gap",
        "queue-delay",
    }
    from polisyos.runtime.quality.candidate_firewall import (
        CandidateFirewallError,
        assert_no_candidate_authority_laundering,
    )
    from polisyos.runtime.quality.hypothesis_ledger import HypothesisLedger

    persisted_ledger = HypothesisLedger.model_validate(ledger)
    for entry in entries:
        assert entry["admission_state"] == "candidate_unverified"
        assert "operative_world_write" in entry["authority_envelope"]["may_not_use_for"]
        for slot in ("posterior_write", "operative_world_write"):
            with pytest.raises(
                CandidateFirewallError, match="candidate_firewall_candidate_unverified"
            ):
                assert_no_candidate_authority_laundering(
                    {"candidate_ref": entry["candidate_ref"]},
                    hypothesis_ledger=persisted_ledger,
                    authority_slots=(slot,),
                    surface=slot,
                )
        evidence = entry["content"]["natively_recomputed_measurement_value"]
        assert evidence["objective"]["next_action"] == "request_measurement"
        assert evidence["objective"]["net_value"] > 0
        assert evidence["objective"]["request"]["cost_unit"] == _LOSS_UNIT
        assert evidence["cost_basis"]["total"] == pytest.approx(9.5)
        assert evidence["cost_basis"]["cost_ceiling"] == 10

    first_ref = selected_reads[0][0]
    old_read = _native_cli(store.root, trust_path, "--read", _write_ref(tmp_path, first_ref, 1))
    assert old_read["question_accounting"]["observed_opportunities"] == 2
    assert old_read["question_accounting"]["candidate_occurrences"] == 2
    assert len(old_read["hypothesis_ledger"]["entries"]) == 2

    # Labels are presentation aliases; a changed mechanism gets a distinct revision.
    questions_by_id = {q.question_id: q for q in plan.research_questions}
    profiles = {h.hypothesis_id: h for h in plan.hypotheses}
    renamed = questions_by_id["coverage-gap"].model_copy(update={"display_label": "Coverage check"})
    assert o2._research_question_candidate_id(
        plan.scope, renamed, profiles
    ) == o2._research_question_candidate_id(plan.scope, questions_by_id["coverage-gap"], profiles)
    changed_hypotheses = {
        **profiles,
        "coverage-mechanism": profiles["coverage-mechanism"].model_copy(
            update={"rivals": ("staffing-capacity",)}
        ),
    }
    assert o2._research_question_candidate_id(
        plan.scope, questions_by_id["coverage-gap"], changed_hypotheses
    ) != o2._research_question_candidate_id(plan.scope, questions_by_id["coverage-gap"], profiles)
    other_scope = plan.scope.model_copy(update={"population": "rural-depots"})
    assert o2._research_question_candidate_id(
        other_scope, questions_by_id["coverage-gap"], profiles
    ) != o2._research_question_candidate_id(plan.scope, questions_by_id["coverage-gap"], profiles)

    # A second signed plan under the same scope cannot silently open another ledger.
    renamed_plan_draft = plan.model_copy(
        update={
            "plan_id": "l11-o2-renamed-plan",
            "commission_ref": None,
            "research_questions": (renamed, questions_by_id["queue-delay"]),
        }
    )
    renamed_commission = ExploratoryResearchCommission(
        commission_id="local-l11-renamed-plan-assignment",
        plan_id=renamed_plan_draft.plan_id,
        plan_content_sha256=o2._plan_design_digest(renamed_plan_draft),
        scope=plan.scope,
        question_voi_refs={
            question.question_id: question.value_of_information_ref
            for question in renamed_plan_draft.research_questions
        },
        topic="Same underlying local measurement with a renamed display label.",
        recipient_identity="l11-local-test-recipient",
        allowed_data_system=plan.scope.measurement_system,
        issued_at=_BASE - timedelta(days=2),
        deadline=_BASE + timedelta(days=4),
        budget_ceiling=20,
        budget_unit=_LOSS_UNIT,
    )
    renamed_commission_ref = _sign(
        store,
        persist_exploratory_commission(store, renamed_commission),
        keys["task-owner"],
        "task-owner",
    )
    renamed_plan = renamed_plan_draft.model_copy(update={"commission_ref": renamed_commission_ref})
    renamed_plan_ref = _sign(
        store,
        persist_exploratory_plan(store, renamed_plan),
        keys["designer"],
        "designer",
    )
    assert o2._research_question_candidate_id(
        renamed_plan.scope,
        renamed_plan.research_questions[0],
        {row.hypothesis_id: row for row in renamed_plan.hypotheses},
    ) == o2._research_question_candidate_id(plan.scope, questions_by_id["coverage-gap"], profiles)
    with pytest.raises(ExploratoryMonitoringError, match="preregistration_already_bound"):
        execute_exploratory_monitoring(
            store,
            ExploratoryMonitoringRequest.model_validate(
                {"operation": {"kind": "register", "plan_ref": renamed_plan_ref}}
            ),
            trust=trust,
        )
    reopened_ledger = read_exploratory_monitoring(store, latest_ref, trust=trust).hypothesis_ledger
    assert reopened_ledger is not None
    assert reopened_ledger.model_dump(mode="json") == ledger


def test_task_owner_revocation_after_input_selection_blocks_candidate_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An immutable stop wins between sealed input selection and candidate persistence."""
    store = FileSystemCAS(tmp_path / "cas")
    plan, plan_ref, trust, keys = _new_case(store, windows_count=1)
    registration = ExploratoryMonitoringRequest.model_validate(
        {"operation": {"kind": "register", "plan_ref": plan_ref}}
    )
    registration_ref = execute_exploratory_monitoring(store, registration, trust=trust)
    request = _look_request(store, plan, plan_ref, 1, keys)
    interrupted = request.operation
    assert isinstance(interrupted, o2._Look)
    fired = False

    def revoke_after_selected_inputs(
        selected_plan: ExploratoryMonitoringPlan,
        look_number: int,
        pairs: dict[str, tuple[list[int], list[int]]],
    ) -> tuple[o2.ExploratoryTestReading, ...]:
        nonlocal fired
        assert not fired
        fired = True
        assert selected_plan == plan
        assert look_number == 1
        assert sum(len(before) for before, _ in pairs.values()) == 48
        assert selected_plan.commission_ref is not None
        stop = ExploratoryResearchStop(
            stop_id="source-rights-revoked-after-selection",
            commission_ref=selected_plan.commission_ref,
            plan_ref=plan_ref,
            prior_ref=registration_ref,
            interrupted_look=interrupted,
            reason="source_permission_revoked",
            stopped_at=plan.windows[0].end + timedelta(minutes=1),
        )
        stop_ref = _sign(
            store,
            persist_exploratory_task_stop(store, stop),
            keys["task-owner"],
            "task-owner",
        )
        stopped_ref = execute_exploratory_monitoring(
            store,
            ExploratoryMonitoringRequest.model_validate(
                {"operation": {"kind": "stop", "stop_ref": stop_ref}}
            ),
            trust=trust,
        )
        assert stopped_ref == registration_ref
        raise ExploratoryMonitoringError("monitoring_research_task_stopped")

    monkeypatch.setattr(o2, "_paired_look", revoke_after_selected_inputs)
    with pytest.raises(ExploratoryMonitoringError, match="research_task_stopped"):
        execute_exploratory_monitoring(store, request, trust=trust)
    assert fired

    opened = read_exploratory_monitoring(store, registration_ref, trust=trust)
    assert opened.research_stop is not None
    assert opened.research_stop.reason == "source_permission_revoked"
    assert opened.research_stop.interrupted_look == interrupted
    assert opened.research_stop_ref is not None
    assert opened.remaining_looks == 0
    assert opened.observed_test_denominator == 0
    assert opened.cumulative_candidates == 0
    assert opened.hypothesis_ledger_ref is None
    with pytest.raises(ExploratoryMonitoringError, match="research_task_stopped"):
        execute_exploratory_monitoring(store, request, trust=trust)

    stop_manifest = store.get_manifest(opened.research_stop_ref)
    assert list(stop_manifest.inputs) == o2._stop_inputs(opened.research_stop)
    assert store.verify_signature(
        opened.research_stop_ref,
        _trust_verifier(trust.task_owner),
    ).ok


@pytest.mark.parametrize(
    ("falsifier", "expected_error"),
    [
        ("gross_evsi", "research_question_voi_scope_or_objective_mismatch"),
        ("commission_budget", "research_question_commission_budget_exceeded"),
    ],
)
def test_signed_o2_plan_recomputes_value_and_budget_before_effect(
    tmp_path: Path, falsifier: str, expected_error: str
) -> None:
    """A valid signature cannot advance an inflated VOI record or an over-budget plan."""
    store = FileSystemCAS(tmp_path / "cas")
    plan, plan_ref, trust, keys = _new_case(store, windows_count=1)
    assert plan.commission_ref is not None
    commission = ExploratoryResearchCommission.model_validate_json(
        store.get_bytes(plan.commission_ref)
    )
    question = plan.research_questions[0]
    changed_question = question
    budget_ceiling = commission.budget_ceiling
    if falsifier == "gross_evsi":
        report = load_voi_run_report(store, question.value_of_information_ref)
        measurement = report.decisions[0]
        metadata = deepcopy(measurement.metadata)
        objective = metadata["measurement_voi"]["objectives"][0]
        assert objective["gross_evsi"] == pytest.approx(30)
        objective["gross_evsi"] = 3000.0
        changed_report = report.model_copy(
            update={"decisions": [measurement.model_copy(update={"metadata": metadata})]}
        )
        changed_ref = persist_voi_run_report(store, changed_report)
        assert store.verify(changed_ref).ok
        assert (
            store.get_manifest(changed_ref).inputs
            == store.get_manifest(question.value_of_information_ref).inputs
        )
        changed_question = question.model_copy(update={"value_of_information_ref": changed_ref})
    else:
        budget_ceiling = 18

    questions = (changed_question, *plan.research_questions[1:])
    draft = plan.model_copy(update={"commission_ref": None, "research_questions": questions})
    changed_commission = commission.model_copy(
        update={
            "budget_ceiling": budget_ceiling,
            "plan_content_sha256": o2._plan_design_digest(draft),
            "question_voi_refs": {
                row.question_id: row.value_of_information_ref for row in questions
            },
        }
    )
    commission_ref = _sign(
        store,
        persist_exploratory_commission(store, changed_commission),
        keys["task-owner"],
        "task-owner",
    )
    changed_plan = draft.model_copy(update={"commission_ref": commission_ref})
    changed_plan_ref = _sign(
        store, persist_exploratory_plan(store, changed_plan), keys["designer"], "designer"
    )
    changed_request = ExploratoryMonitoringRequest.model_validate(
        {"operation": {"kind": "register", "plan_ref": changed_plan_ref}}
    )
    assert not o2._frontier_path(store, plan.scope).exists()
    with pytest.raises(ExploratoryMonitoringError, match=expected_error):
        execute_exploratory_monitoring(store, changed_request, trust=trust)
    assert not o2._frontier_path(store, plan.scope).exists()

    valid_request = ExploratoryMonitoringRequest.model_validate(
        {"operation": {"kind": "register", "plan_ref": plan_ref}}
    )
    accepted = execute_exploratory_monitoring(store, valid_request, trust=trust)
    readback = read_exploratory_monitoring(store, accepted, trust=trust)
    assert readback.observed_test_denominator == 0
    assert readback.remaining_looks == 1


def _trust_verifier(signer: MonitoringSigner) -> Ed25519Verifier:
    verifier = Ed25519Verifier(strict_identity=True)
    verifier.load_trusted_key_pem(signer.public_key_pem.encode(), identity=signer.identity)
    return verifier


def _write_ref(tmp_path: Path, ref: ArtifactRef, suffix: int) -> Path:
    path = tmp_path / f"read-{suffix}.json"
    path.write_text(ref.model_dump_json(), encoding="utf-8")
    return path


def _native_cli(cas_root: Path, trust_path: Path, mode: str, value_path: Path) -> dict[str, object]:
    """Use the installed CLI entry point so each selection is freshly reopened."""
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[3]
    command = [
        str(Path(sys.executable).with_name("polisyos")),
        "scientist",
        "explore-policy-outcomes",
        "--cas-root",
        str(cas_root),
        "--trust",
        str(trust_path),
        mode,
        str(value_path),
    ]
    completed = subprocess.run(
        command,
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert completed.returncode == 0, completed.stderr
    import json

    payload = json.loads(completed.stdout)
    assert isinstance(payload, dict)
    return payload
