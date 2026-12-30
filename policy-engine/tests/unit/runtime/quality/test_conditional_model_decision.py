"""Exercise a competing-model decision and bound observations using fresh CLI readers."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime
from fractions import Fraction
from hashlib import sha256
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactRef,
    FileSystemCAS,
    InputRef,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.runtime.quality.conditional_model_decision import (
    ConditionalModelDecisionRead,
    ConditionalModelDecisionRequest,
    DecisionStratum,
    DiscriminatingProbe,
    FiniteTrialObservation,
    execute_conditional_model_decision,
    persist_finite_trial_observation,
    read_conditional_model_decision,
)
from polisyos.runtime.quality.n5_modelwise_program_comparison import execute_modelwise_program
from polisyos.scientist.evidence.claims.models import ClaimPublishability, ClaimSupportStatus
from polisyos.scientist.methods.search.measurement_voi import MeasurementScope
from tests.unit.runtime.quality.test_n5_modelwise_program_comparison import (
    _Selection,
)
from tests.unit.runtime.quality.test_n5_modelwise_program_comparison import (
    selection as _native_selection,
)

if TYPE_CHECKING:
    from pathlib import Path

_CANON = CanonSpec(forbid_floats=False)
_CAPTURE_KIND = "fixture.controlled_trial_capture"
native_selection = _native_selection


def _day(day: int) -> datetime:
    return datetime(2026, 12, day, 10, tzinfo=UTC)


def _request(ref: ArtifactRef) -> ConditionalModelDecisionRequest:
    return ConditionalModelDecisionRequest(
        case_id="scoped-finite-trial",
        comparison_ref=ref,
        scope=MeasurementScope(
            measure="risk",
            unit="probability",
            estimand="one-step event rate",
            population="wartime_msme",
            horizon_days=5,
            denominator={"small-firms": 8, "other-firms": 8},
        ),
        measurement_version="controlled-trial-risk/1",
        strata=(
            DecisionStratum(group="small-firms", hard_loss_ceiling=0.9, native_row_index=0),
            DecisionStratum(group="other-firms", hard_loss_ceiling=0.85, native_row_index=1),
        ),
        decision_started_at=_day(1),
        as_of=_day(1),
        probe=DiscriminatingProbe(
            group="small-firms",
            arm="alternative",
            threshold=0.25,
            expected_by=_day(3),
            decision_deadline=_day(5),
            on_time_probability=1,
            cost=0.025,
            cost_unit="probability",
            addressee="controlled-trial-collector",
        ),
    )


def _cli_process(path: Path, arg: str, input_path: Path) -> ConditionalModelDecisionRead:
    completed = subprocess.run(
        (
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "n5-compare-models",
            "--cas-root",
            str(path / "cas"),
            arg,
            str(input_path),
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return ConditionalModelDecisionRead.model_validate_json(completed.stdout)


def _fresh(
    path: Path, name: str, ref: ArtifactRef, *, independent_process: bool = False
) -> ConditionalModelDecisionRead:
    locator = path / f"{name}-ref.json"
    locator.write_text(ref.model_dump_json(), encoding="utf-8")
    result = (
        _cli_process(path, "--read-conditional", locator)
        if independent_process
        else read_conditional_model_decision(FileSystemCAS(path / "cas"), ref)
    )
    (path / f"{name}-reader.json").write_text(result.model_dump_json(indent=2), encoding="utf-8")
    return result


def _save_decision_variant(
    store: FileSystemCAS,
    ref: ArtifactRef,
    payload: dict[str, object],
    *,
    schema: SchemaInfo | None = None,
) -> ArtifactRef:
    manifest = store.get_manifest(ref)
    return store.put_json(
        payload,
        PutOptions(
            kind=ref.kind,
            media_type=ref.media_type,
            schema=schema if schema is not None else manifest.artifact_schema,
            inputs=manifest.inputs,
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )


def _capture(
    store: FileSystemCAS,
    request: ConditionalModelDecisionRequest,
    *,
    edition: str,
    outcome_count: int,
    prefix: str,
    source_parent: ArtifactRef | None = None,
    population: str | None = None,
    count: int = 8,
) -> tuple[ArtifactRef, FiniteTrialObservation]:
    scope = request.scope
    if population is not None:
        scope = scope.model_copy(update={"population": population})
    observed = FiniteTrialObservation(
        case_id=request.case_id,
        scope=scope,
        measurement_version=request.measurement_version,
        region="UA-30",
        group=request.probe.group,
        arm=request.probe.arm,
        observed_at=_day(2),
        available_at=_day(3),
        outcomes={f"{prefix}-{index}": index < outcome_count for index in range(count)},
        source_ref=request.comparison_ref,
    )
    payload = {
        "edition": edition,
        "capture": observed.model_dump(mode="json", exclude={"source_ref"}),
    }
    inputs = (
        [input_ref_from_artifact_ref(source_parent, role="copied_from")] if source_parent else []
    )
    source = store.put_json(
        payload,
        PutOptions(kind=_CAPTURE_KIND, media_type="application/json", inputs=inputs),
        canon_spec=_CANON,
        return_selected_profile=True,
    )
    observation = observed.model_copy(update={"source_ref": source})
    return persist_finite_trial_observation(store, observation), observation


def _circular_capture(store: FileSystemCAS, observation: FiniteTrialObservation) -> ArtifactRef:
    payload = {
        "edition": "circular",
        "capture": observation.model_dump(mode="json", exclude={"source_ref"}),
    }
    digest = ArtifactID.from_sha256_hex(sha256(to_canonical_bytes(payload, _CANON)).hexdigest())
    source = store.put_json(
        payload,
        PutOptions(
            kind=_CAPTURE_KIND,
            media_type="application/json",
            inputs=[InputRef(artifact_id=digest, role="self_citation")],
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )
    circular = observation.model_copy(update={"source_ref": source})
    with pytest.raises(ValueError, match="finite_trial_observation_source_unresolved"):
        persist_finite_trial_observation(store, circular)
    # The reader must see the same selected circular lineage even after bypassed production.
    normal = persist_finite_trial_observation(store, observation)
    return store.put_json(
        circular,
        PutOptions(
            kind=normal.kind,
            media_type=normal.media_type,
            schema=store.get_manifest(normal).artifact_schema,
            inputs=[input_ref_from_artifact_ref(source, role="independent_capture")],
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )


def test_contested_native_decision_retains_hard_limits_on_evidence_update(
    native_selection: _Selection,
) -> None:
    path, store, native, _ = native_selection
    request = _request(execute_modelwise_program(store, native))
    request_path = path / "conditional-intake.json"
    request_path.write_text(request.model_dump_json(indent=2), encoding="utf-8")
    emitted = _cli_process(path, "--conditional-request", request_path)
    initial = _fresh(path, "initial-case", emitted.decision_ref, independent_process=True)
    assert initial == emitted
    assert initial.result.support is ClaimSupportStatus.CONTESTED
    assert initial.result.next_step == "request_probe"
    left, right = initial.result.branches

    # An independent finite oracle starts with both structural equations.
    enacted, proposed = Fraction(5, 2), Fraction(3)
    for branch, prior_offset, sign in ((left, 1, 1), (right, 3, -1)):
        for arm, income in (("enacted", enacted), ("alternative", proposed)):
            per_group = tuple(
                Fraction(1 + prior_offset * z, 4) + sign * (income - 2) / 4 for z in (0, 1)
            )
            assert tuple(
                branch.group_losses[arm][group] for group in ("small-firms", "other-firms")
            ) == tuple(map(float, per_group))
            assert branch.losses[arm] == float(sum(per_group) / 2)
    assert left.preferred_options == ("enacted",)
    assert right.preferred_options == ("alternative",)
    assert right.hard_limit_violations["enacted"] == ("other-firms",)
    assert initial.result.conditional_options == ("alternative",)
    value = Fraction(1, 2) - (Fraction(1, 2) + Fraction(3, 8)) / 2
    assert initial.result.probe.gross_value == float(value)
    assert initial.result.probe.net_value == pytest.approx(float(value - Fraction(1, 40)))
    assert tuple((item.signal, item.options) for item in initial.result.probe.signal_decisions) == (
        ("at_or_above", ("enacted",)),
        ("below", ("alternative",)),
    )

    valid, observed = _capture(store, request, edition="new", outcome_count=4, prefix="sample")
    repeated, _ = _capture(
        store,
        request,
        edition="reprint",
        outcome_count=4,
        prefix="reprint",
        source_parent=observed.source_ref,
    )
    outside, _ = _capture(
        store,
        request,
        edition="other-population",
        outcome_count=0,
        prefix="unsuitable",
        population="urban_students",
    )
    weak, _ = _capture(
        store,
        request,
        edition="incomplete",
        outcome_count=0,
        prefix="weak",
        count=4,
    )
    circular = _circular_capture(store, observed)
    case_update = request.model_copy(
        update={
            "as_of": _day(3),
            "observations": (valid, repeated, outside, circular, weak),
            "previous_ref": initial.decision_ref,
        }
    )
    successor = execute_conditional_model_decision(store, case_update)
    updated = _fresh(path, "independent-observation", successor, independent_process=True)
    assert updated.newly_incompatible_models == (right.model_ref,)
    assert updated.previous_options == ("alternative",)
    assert updated.result.conditional_options == ("enacted",)
    assert updated.result.common_options == ("enacted",)
    assert updated.result.effective_independent_observations == 1
    assert updated.result.support is ClaimSupportStatus.WEAKLY_SUPPORTED
    assert tuple(row.status for row in updated.result.evidence) == (
        "eligible",
        "dependent",
        "scope_mismatch",
        "cyclic_or_unresolved",
        "incomplete_population",
    )
    assert updated.result.evidence[0].observed_fraction == float(Fraction(4, 8))
    assert (
        updated.result.hard_group_limits
        == initial.result.hard_group_limits
        == {
            "small-firms": 0.9,
            "other-firms": 0.85,
        }
    )
    assert updated.result.branches[1].hard_limit_violations == right.hard_limit_violations
    assert updated.result.law == updated.result.mandate == "unestablished"
    assert updated.result.publishability is ClaimPublishability.BLOCKED
    # A content-addressed, schema-correct saved result still has to match live computation.
    stored = load_core_json_artifact(store, successor)
    stored["result"]["effective_independent_observations"] += 1
    overstated = _save_decision_variant(store, successor, stored)
    with pytest.raises(ValueError, match="conditional_model_decision_replay_mismatch"):
        read_conditional_model_decision(store, overstated)

    wrong_lineage = observed.model_copy(
        update={"outcomes": dict.fromkeys(observed.outcomes, False)}
    )
    with pytest.raises(ValueError, match="finite_trial_observation_capture_mismatch"):
        persist_finite_trial_observation(store, wrong_lineage)

    # Same row count and broader citations do not turn this result into stronger evidence.
    another_reprint, _ = _capture(
        store,
        request,
        edition="reprint-2",
        outcome_count=0,
        prefix="another-reprint",
        source_parent=observed.source_ref,
    )
    inflated = case_update.model_copy(
        update={"observations": (another_reprint, repeated, valid, circular, outside)}
    )
    inflated_result = _fresh(
        path, "duplicate-and-cycle", execute_conditional_model_decision(store, inflated)
    ).result
    assert len(inflated_result.evidence) == len(updated.result.evidence)
    assert (
        inflated_result.effective_independent_observations
        == updated.result.effective_independent_observations
    )
    assert inflated_result.support == updated.result.support
    assert inflated_result.conditional_options == updated.result.conditional_options
    assert inflated_result.publishability == updated.result.publishability

    # A new independent opposite measurement keeps the open disagreement visible.
    conflicting, _ = _capture(
        store,
        request,
        edition="separate-census",
        outcome_count=0,
        prefix="another-sample",
    )
    disagreement = case_update.model_copy(update={"observations": (valid, conflicting)})
    disputed = _fresh(path, "disagreement", execute_conditional_model_decision(store, disagreement))
    assert disputed.result.support is ClaimSupportStatus.CONTESTED
    assert disputed.result.effective_independent_observations == 2
    assert disputed.result.conditional_options == initial.result.conditional_options
    assert {row.signal for row in disputed.result.evidence} == {"at_or_above", "below"}
    assert disputed.result.branches == initial.result.branches
    assert disputed.newly_incompatible_models == ()
    assert "independent_observations_disagree" in disputed.result.limitations

    # Reordering does not move the zero-outcome probe to the second native row.
    reordered = case_update.model_copy(
        update={"strata": tuple(reversed(request.strata)), "observations": (conflicting,)}
    )
    reordered_ref = execute_conditional_model_decision(store, reordered)
    reordered_opened = _fresh(path, "reordered-strata", reordered_ref)
    assert reordered_opened.previous_ref == initial.decision_ref
    assert reordered_opened.previous_rule_version == initial.result.rule_version
    assert reordered_opened.result.native_row_indexes == {"small-firms": 0, "other-firms": 1}
    assert tuple(branch.probe_value for branch in reordered_opened.result.branches) == (0.5, 0.0)
    assert reordered_opened.newly_incompatible_models == (left.model_ref,)
    assert reordered_opened.result.conditional_options == ("alternative",)

    small, other = request.strata
    swapped = reordered.model_copy(
        update={
            "strata": (
                small.model_copy(update={"native_row_index": 1}),
                other.model_copy(update={"native_row_index": 0}),
            )
        }
    )
    with pytest.raises(ValueError, match="conditional_model_decision_update_scope_mismatch"):
        execute_conditional_model_decision(store, swapped)
    for index, error in (
        (None, "conditional_model_decision_native_strata_binding_mismatch"),
        (0, "conditional_model_decision_native_strata_binding_mismatch"),
        (2, "conditional_model_decision_comparison_scope_mismatch"),
    ):
        bad = request.model_copy(
            update={"strata": (small, other.model_copy(update={"native_row_index": index}))}
        )
        with pytest.raises(ValueError, match=error):
            execute_conditional_model_decision(store, bad)

    delayed_probe = request.probe.model_copy(update={"expected_by": _day(5)})
    delayed_case = request.model_copy(
        update={"case_id": "late-controlled-trial", "probe": delayed_probe}
    )
    delayed = _fresh(
        path, "late-observation-case", execute_conditional_model_decision(store, delayed_case)
    )
    assert delayed.result.probe.gross_value == initial.result.probe.gross_value
    assert delayed.result.probe.net_value == pytest.approx(-float(Fraction(1, 40)))
    assert delayed.result.next_step == "retain_conditional_comparison"
    assert delayed.result.branches == initial.result.branches


def test_complete_probe_refuting_all_models_withholds_current_preference(
    native_selection: _Selection,
) -> None:
    path, store, native, _ = native_selection
    request = _request(execute_modelwise_program(store, native))
    request = request.model_copy(
        update={"probe": request.probe.model_copy(update={"threshold": 0.6})}
    )
    initial_ref = execute_conditional_model_decision(store, request)
    initial = read_conditional_model_decision(store, initial_ref).result
    assert tuple(branch.probe_value for branch in initial.branches) == (0.5, 0.0)
    assert tuple(branch.predicted_signal for branch in initial.branches) == ("below", "below")
    assert initial.conditional_options == ("alternative",)

    # Keep an issued v1 predecessor with the same frozen scope and selection.
    legacy_rule = "conditional_model_decision.v1"
    legacy_schema = SchemaInfo(name=f"polisyos.{initial_ref.kind}", version="1")
    declared_limitations = {
        "native_stratum_group_mapping_declared",
        "observation_population_roster_unverified",
    }
    legacy_baseline = initial.model_copy(
        update={
            "rule_version": legacy_rule,
            "native_row_indexes": None,
            "limitations": tuple(
                row for row in initial.limitations if row not in declared_limitations
            ),
        }
    )
    legacy_initial = load_core_json_artifact(store, initial_ref)
    legacy_initial["request"]["strata"] = [
        {"group": row.group, "hard_loss_ceiling": row.hard_loss_ceiling} for row in request.strata
    ]
    legacy_initial["result"] = legacy_baseline.model_dump(mode="json", exclude_none=True)
    previous_ref = _save_decision_variant(store, initial_ref, legacy_initial, schema=legacy_schema)

    matching, _ = _capture(store, request, edition="matching", outcome_count=4, prefix="matching")
    incomplete, _ = _capture(
        store, request, edition="incomplete", outcome_count=4, prefix="incomplete", count=4
    )
    contradicting, _ = _capture(
        store, request, edition="contradicting", outcome_count=6, prefix="contradicting"
    )
    update = request.model_copy(update={"as_of": _day(3), "previous_ref": previous_ref})
    for ref, status, fraction, signal in (
        (matching, "eligible", 0.5, "below"),
        (incomplete, "incomplete_population", None, None),
    ):
        control = update.model_copy(update={"observations": (ref,)})
        opened = _fresh(path, status, execute_conditional_model_decision(store, control))
        row = opened.result.evidence[0]
        assert (row.status, row.observed_fraction, row.signal) == (status, fraction, signal)
        assert opened.newly_incompatible_models == ()
        assert opened.result.branches == initial.branches
        assert opened.result.conditional_options == initial.conditional_options
        assert opened.result.support is ClaimSupportStatus.CONTESTED

    update = update.model_copy(update={"observations": (contradicting,)})
    current_ref = execute_conditional_model_decision(store, update)
    opened = _fresh(path, "all-incompatible", current_ref, independent_process=True)
    result = opened.result
    assert opened.previous_ref == previous_ref
    assert opened.previous_options == initial.conditional_options
    assert opened.previous_rule_version == legacy_rule
    assert opened.newly_incompatible_models == tuple(
        branch.model_ref for branch in initial.branches
    )
    assert not opened.historical_rule
    assert result.rule_version == "conditional_model_decision.v2"
    assert result.effective_independent_observations == 1
    row = result.evidence[0]
    assert (row.observation_ref, row.status, row.observed_fraction, row.signal) == (
        contradicting,
        "eligible",
        0.75,
        "at_or_above",
    )
    assert result.branches == tuple(
        branch.model_copy(
            update={
                "support": ClaimSupportStatus.REFUTED,
                "reason": "incompatible_probe_signal",
            }
        )
        for branch in initial.branches
    )
    assert result.hard_group_limits == initial.hard_group_limits
    assert result.common_options == result.conditional_options == ()
    assert result.support is ClaimSupportStatus.UNSUPPORTED
    assert result.next_step == "retain_conditional_comparison"
    assert result.probe.gross_value is result.probe.net_value is None
    assert result.probe.signal_decisions == ()
    assert result.native_row_indexes == {"small-firms": 0, "other-firms": 1}
    assert declared_limitations.issubset(result.limitations)
    assert "none_of_the_candidate_models_explains_the_signal" in result.limitations
    assert "no_common_arm_within_all_hard_group_limits" not in result.limitations
    assert result.authoritative_for == "candidate_analysis"
    assert result.publishability is ClaimPublishability.BLOCKED

    # Reopen what v1 issued for the same update. Its known fallback is historical.
    legacy_updated = load_core_json_artifact(store, current_ref)
    legacy_updated["request"]["strata"] = legacy_initial["request"]["strata"]
    legacy_result = legacy_baseline.model_copy(
        update={
            "as_of": result.as_of,
            "evidence": result.evidence,
            "effective_independent_observations": 1,
            "probe": initial.probe.model_copy(update={"timely_probability": 0.0}),
            "limitations": (
                *legacy_baseline.limitations,
                "none_of_the_candidate_models_explains_the_signal",
            ),
        }
    )
    legacy_updated["result"] = legacy_result.model_dump(mode="json", exclude_none=True)
    legacy_ref = _save_decision_variant(store, current_ref, legacy_updated, schema=legacy_schema)
    historical = _fresh(path, "as-issued-v1", legacy_ref, independent_process=True)
    assert historical.historical_rule
    assert historical.result == legacy_result
    assert historical.previous_options == initial.conditional_options

    # A duplicate and an inadmissible capture cannot receive credit for prior incompatibility.
    continued = update.model_copy(
        update={
            "as_of": _day(4),
            "observations": (contradicting, contradicting, incomplete),
            "previous_ref": legacy_ref,
        }
    )
    continued_ref = execute_conditional_model_decision(store, continued)
    continued_read = _fresh(path, "cross-rule-prior-incompatibility", continued_ref)
    assert continued_read.previous_ref == legacy_ref
    assert continued_read.previous_rule_version == legacy_rule
    assert continued_read.previous_options == initial.conditional_options
    assert continued_read.newly_incompatible_models == ()
    assert continued_read.result.effective_independent_observations == 1
    assert tuple(row.status for row in continued_read.result.evidence) == (
        "eligible",
        "dependent",
        "incomplete_population",
    )
    assert continued_read.result.branches == result.branches
    assert continued_read.result.support is ClaimSupportStatus.UNSUPPORTED
    assert continued_read.result.common_options == continued_read.result.conditional_options == ()

    wrong_rule = _save_decision_variant(store, current_ref, legacy_updated)
    with pytest.raises(ValueError, match="conditional_model_decision_rule_mismatch"):
        read_conditional_model_decision(store, wrong_rule)
    del legacy_updated["result"]["rule_version"]
    missing_rule = _save_decision_variant(store, current_ref, legacy_updated)
    with pytest.raises(ValidationError, match=r"result\.rule_version"):
        read_conditional_model_decision(store, missing_rule)
