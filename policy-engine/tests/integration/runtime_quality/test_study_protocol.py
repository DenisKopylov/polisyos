"""Verify preregistered windows against independent signed observations."""

from __future__ import annotations

import subprocess
import sys
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from polisyos.core import RunManifest
from polisyos.core.artifacts import (
    ArtifactRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_for_manifest,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run import RunContext
from polisyos.ir.analytics.causal_graph import (
    CausalEdge,
    CausalGraphModel,
    EdgeMark,
    GraphType,
    persist_causal_graph_model,
)
from polisyos.runtime.quality.rollout_evaluation import (
    RolloutEvaluationRequest,
    execute_rollout_evaluation,
)
from polisyos.runtime.quality.study_protocol import (
    StudyAssignment,
    StudyExposure,
    StudyExposureUnit,
    StudyInstrumentAssumption,
    StudyInstrumentBasis,
    StudyInstrumentUnit,
    StudyOutcome,
    StudyOutcomeUnit,
    StudyProtocolRead,
    StudyProtocolRequest,
    StudyRegistration,
    _window,
    execute_study_protocol,
    persist_study_exposure,
    persist_study_instrument_basis,
    persist_study_outcome,
    persist_study_registration,
    read_study_protocol,
)
from tests._helpers.study_protocol import make_study_case
from tests.unit.runtime.quality.test_rollout_evaluation import _AS_OF, _basis, _profile

if TYPE_CHECKING:
    from pathlib import Path

    from tests._helpers.study_protocol import StudyCase


@pytest.fixture(scope="module")
def study(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, StudyCase]:
    root = tmp_path_factory.mktemp("analyst-study")
    store, trajectory_ref, trust = _basis(root)
    request = RolloutEvaluationRequest(
        trajectory_ref=trajectory_ref, as_of=_AS_OF, profile=_profile()
    )
    rollout_ref = execute_rollout_evaluation(store, request, trust=trust)
    return root, make_study_case(store, rollout_ref=rollout_ref, trajectory_trust=trust.trajectory)


def _analyst(
    root: Path, case: StudyCase, selection: StudyProtocolRequest | ArtifactRef, name: str
) -> StudyProtocolRead:
    mode = "request" if isinstance(selection, StudyProtocolRequest) else "read"
    source = root / f"{name}.{mode}.json"
    source.write_text(selection.model_dump_json(indent=2) + "\n", encoding="utf-8")
    trust_path = root / "study-trust.json"
    trust_path.write_text(case.trust.model_dump_json(indent=2) + "\n", encoding="utf-8")
    process = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "review-study-protocol",
            "--cas-root",
            str(case.store.root),
            "--trust",
            str(trust_path),
            "--" + mode,
            str(source),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    (root / f"{name}.stderr.txt").write_text(process.stderr, encoding="utf-8")
    assert process.returncode == 0, process.stderr
    (root / f"{name}.output.json").write_text(process.stdout, encoding="utf-8")
    return StudyProtocolRead.model_validate_json(process.stdout)


def _return(case: StudyCase, outcome: StudyOutcome) -> ArtifactRef:
    return case.sign("outcome", persist_study_outcome(case.store, outcome))


def _produce(case: StudyCase, root: Path, name: str, **updates: object) -> StudyProtocolRead:
    request = case.request.model_copy(update=updates)
    ref = execute_study_protocol(case.store, request, trust=case.trust)
    audited = read_study_protocol(case.store, ref, trust=case.trust)
    (root / f"{name}.output.json").write_text(
        audited.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    return audited


def _coverage_fixture(
    case: StudyCase,
    *,
    received: int,
    unknown: int = 0,
) -> tuple[StudyRegistration, StudyExposure]:
    """Build a complete pre-enumerated roster with a controlled receipt partition."""
    window = case.registration.windows[0]
    treatment_group = next(
        row.group for row in case.registration.assignments if row.arm == "treatment"
    )
    comparison_group = next(
        row.group for row in case.registration.assignments if row.arm == "comparison"
    )
    assignments = (
        *(
            StudyAssignment(
                unit_id=f"coverage-treatment-{index}", group=treatment_group, arm="treatment"
            )
            for index in range(100)
        ),
        *(
            StudyAssignment(
                unit_id=f"coverage-comparison-{index}", group=comparison_group, arm="comparison"
            )
            for index in range(100)
        ),
    )
    registration = case.registration.model_copy(update={"assignments": assignments})
    received_at = window.start_at - timedelta(minutes=1)
    seen_at = window.start_at - timedelta(minutes=2)
    treatment_units = tuple(
        StudyExposureUnit(
            unit_id=row.unit_id,
            receipt_status=(
                "received"
                if index < received
                else "unknown"
                if index < received + unknown
                else "not_received"
            ),
            received_at=received_at if index < received else None,
        )
        for index, row in enumerate(assignments[:100])
    )
    comparison_units = tuple(
        StudyExposureUnit(unit_id=row.unit_id, receipt_status="not_received")
        for row in assignments[100:]
    )
    exposure = StudyExposure(
        registration_ref=case.request.registration_ref,
        policy_ref=case.registration.policy_ref,
        strategy_id=case.registration.strategy_id,
        scope=case.registration.scope,
        registration_seen_at=seen_at,
        first_at=received_at if received else None,
        observed_until=window.end_at,
        recorded_at=window.end_at + timedelta(minutes=5),
        units=(*treatment_units, *comparison_units),
    )
    return registration, exposure


@pytest.mark.parametrize(
    ("received", "unknown", "expected"),
    [(0, 0, (0, 0)), (5, 0, (5, 5)), (90, 0, (90, 90)), (70, 20, (70, 90))],
)
def test_registered_roster_reports_receipt_bounds_without_promoting_assignment(
    study: tuple[Path, StudyCase],
    received: int,
    unknown: int,
    expected: tuple[int, int],
) -> None:
    """Count receipt evidence separately from the 100-person assignment roster."""
    _, case = study
    registration, exposure = _coverage_fixture(case, received=received, unknown=unknown)
    window = registration.windows[0]

    read = _window(registration, case.request, window, exposure, [], set())

    assert read.treatment_assigned_denominator == 100
    assert read.treatment_receipt_bounds == expected
    assert read.treatment_receipt_unknown_count == unknown
    assert read.status == "unreturned"
    if expected == (0, 0):
        assert sum(row.arm == "treatment" for row in registration.assignments) == 100


def test_unknown_receipt_bounds_narrow_one_person_and_roster_substitution_refuses_bounds(
    study: tuple[Path, StudyCase],
) -> None:
    """Only a newly resolved receipt moves one bound, and a changed roster has no bound."""
    _, case = study
    registration, exposure = _coverage_fixture(case, received=70, unknown=20)
    window = registration.windows[0]
    unknown_index = 70
    unknown_row = exposure.units[unknown_index]

    received_units = (
        *exposure.units[:unknown_index],
        unknown_row.model_copy(
            update={
                "receipt_status": "received",
                "received_at": window.start_at - timedelta(minutes=1),
            }
        ),
        *exposure.units[unknown_index + 1 :],
    )
    received_exposure = exposure.model_copy(update={"units": received_units})
    nonreceipt_units = (
        *exposure.units[:unknown_index],
        unknown_row.model_copy(update={"receipt_status": "not_received", "received_at": None}),
        *exposure.units[unknown_index + 1 :],
    )
    nonreceipt_exposure = exposure.model_copy(update={"units": nonreceipt_units})
    substituted_units = (
        *exposure.units[:-1],
        exposure.units[-1].model_copy(update={"unit_id": "unregistered-substitute"}),
    )
    substituted_exposure = exposure.model_copy(update={"units": substituted_units})

    received_read = _window(registration, case.request, window, received_exposure, [], set())
    nonreceipt_read = _window(registration, case.request, window, nonreceipt_exposure, [], set())
    substituted_read = _window(registration, case.request, window, substituted_exposure, [], set())
    assert received_read.treatment_receipt_bounds == (71, 90)
    assert received_read.treatment_receipt_unknown_count == 19
    assert nonreceipt_read.treatment_receipt_bounds == (70, 89)
    assert nonreceipt_read.treatment_receipt_unknown_count == 19
    assert substituted_read.treatment_receipt_bounds is None
    assert substituted_read.treatment_receipt_unknown_count is None

    with pytest.raises(ValueError, match="study_exposure_denominator_or_clock_invalid"):
        StudyExposure.model_validate(
            exposure.model_dump() | {"units": (*exposure.units[:-1], exposure.units[0])}
        )


@pytest.mark.parametrize("version", ["1.0", "1.1"])
def test_signed_receipts_cannot_cross_exposure_schema_versions(
    study: tuple[Path, StudyCase], version: str
) -> None:
    """A signature cannot let new receipt evidence masquerade as a different schema."""
    _, case = study
    payload = case.exposure.model_dump(mode="json")
    if version == "1.1":
        # Even a single omitted status would otherwise be silently migrated.
        payload["units"][0].pop("receipt_status")
    else:
        # A legacy witness never had a claim of explicit nonreceipt.
        for row in payload["units"]:
            row.pop("receipt_status")
        unreceived = next(row for row in payload["units"] if row["received_at"] is None)
        unreceived["receipt_status"] = "not_received"
    kind = "runtime.quality.study_first_exposure"
    ref = case.store.put_json(
        payload,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=f"polisyos.{kind}", version=version),
            producer=ProducerInfo(
                component="polisyos.runtime.quality.study_protocol", version=version
            ),
            inputs=(
                input_ref_from_artifact_ref(case.request.registration_ref, role="registration"),
                input_ref_from_artifact_ref(case.registration.policy_ref, role="program"),
            ),
        ),
        return_selected_profile=True,
    )
    case.sign("exposure", ref)
    request = case.request.model_copy(update={"exposure_ref": ref, "outcome_refs": ()})
    with pytest.raises(ValueError, match="study_exposure_schema_status_mismatch"):
        execute_study_protocol(case.store, request, trust=case.trust)


def test_signed_v10_exposure_keeps_digest_and_reads_unknown_after_new_v11_evidence(
    study: tuple[Path, StudyCase],
) -> None:
    """Legacy bytes/signature remain intact while null receipt is conservatively unknown."""
    _, case = study
    legacy_payload = case.exposure.model_dump(mode="json")
    for unit in legacy_payload["units"]:
        unit.pop("receipt_status")
    legacy_ref = case.store.put_json(
        legacy_payload,
        PutOptions(
            kind="runtime.quality.study_first_exposure",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.runtime.quality.study_first_exposure", version="1.0"),
            producer=ProducerInfo(
                component="polisyos.runtime.quality.study_protocol", version="1.0"
            ),
            inputs=(
                input_ref_from_artifact_ref(case.request.registration_ref, role="registration"),
                input_ref_from_artifact_ref(case.registration.policy_ref, role="program"),
            ),
        ),
        return_selected_profile=True,
    )
    case.sign("exposure", legacy_ref)
    original_identity = artifact_ref_identity_key(legacy_ref)
    original_digest = case.store.get_manifest(legacy_ref).integrity.sha256
    assert case.store.has_signature(legacy_ref)
    legacy_request = case.request.model_copy(
        update={"exposure_ref": legacy_ref, "outcome_refs": ()}
    )
    legacy_result_ref = execute_study_protocol(case.store, legacy_request, trust=case.trust)
    legacy_before = read_study_protocol(case.store, legacy_result_ref, trust=case.trust)
    assert case.store.get_manifest(legacy_ref).artifact_schema.version == "1.0"
    assert legacy_before.exposure_ref == legacy_ref
    assert legacy_before.windows[0].treatment_receipt_bounds == (
        legacy_before.windows[0].treatment_assigned_denominator,
        legacy_before.windows[0].treatment_assigned_denominator,
    )
    assert legacy_before.windows[0].assignment_deviations is None
    assert "study_exposure_receipt_unknown" in legacy_before.windows[0].issues

    legacy_projection_body = load_core_json_artifact(case.store, legacy_result_ref)
    assert isinstance(legacy_projection_body, dict)
    legacy_projection_body["rule_version"] = "study-protocol.finite-intent-to-treat.v1"
    for window in legacy_projection_body["windows"]:
        window.pop("treatment_assigned_denominator")
        window.pop("treatment_receipt_bounds")
        window.pop("treatment_receipt_unknown_count")
    current_manifest = case.store.get_manifest(legacy_result_ref)
    legacy_projection_ref = case.store.put_json(
        legacy_projection_body,
        PutOptions(
            kind=legacy_result_ref.kind,
            media_type=legacy_result_ref.media_type,
            schema=SchemaInfo(name="polisyos.runtime.quality.study_protocol", version="1.0"),
            producer=ProducerInfo(
                component="polisyos.runtime.quality.study_protocol", version="1.0"
            ),
            inputs=current_manifest.inputs,
        ),
        return_selected_profile=True,
    )
    replayed_legacy_projection = read_study_protocol(
        case.store, legacy_projection_ref, trust=case.trust
    )
    assert replayed_legacy_projection.result_ref == legacy_projection_ref
    assert replayed_legacy_projection.source_artifact_schema_version == "1.0"
    assert (
        replayed_legacy_projection.source_projection_rule_version
        == "study-protocol.finite-intent-to-treat.v1"
    )
    assert replayed_legacy_projection.rule_version == "study-protocol.finite-intent-to-treat.v2"
    assert replayed_legacy_projection.windows == legacy_before.windows

    mislabeled_v1_ref = case.store.put_json(
        load_core_json_artifact(case.store, legacy_result_ref),
        PutOptions(
            kind=legacy_result_ref.kind,
            media_type=legacy_result_ref.media_type,
            schema=SchemaInfo(name="polisyos.runtime.quality.study_protocol", version="1.0"),
            producer=ProducerInfo(
                component="polisyos.runtime.quality.study_protocol", version="1.0"
            ),
            inputs=current_manifest.inputs,
        ),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="study_legacy_projection_profile_mismatch"):
        read_study_protocol(case.store, mislabeled_v1_ref, trust=case.trust)

    changed_unit = case.exposure.units[0]
    changed_exposure = case.exposure.model_copy(
        update={
            "units": (
                changed_unit.model_copy(update={"receipt_status": "unknown", "received_at": None}),
                *case.exposure.units[1:],
            ),
        }
    )
    changed_ref = case.sign("exposure", persist_study_exposure(case.store, changed_exposure))
    changed_result = execute_study_protocol(
        case.store,
        legacy_request.model_copy(update={"exposure_ref": changed_ref}),
        trust=case.trust,
    )
    changed_read = read_study_protocol(case.store, changed_result, trust=case.trust)
    legacy_after = read_study_protocol(case.store, legacy_result_ref, trust=case.trust)

    assert case.store.get_manifest(changed_ref).artifact_schema.version == "1.1"
    assert case.store.get_manifest(changed_ref).producer == ProducerInfo(
        component="polisyos.runtime.quality.study_protocol", version="1.1"
    )
    assert changed_read.windows[0].treatment_receipt_bounds == (
        legacy_before.windows[0].treatment_assigned_denominator - 1,
        legacy_before.windows[0].treatment_assigned_denominator,
    )
    assert legacy_after == legacy_before
    assert artifact_ref_identity_key(legacy_ref) == original_identity
    assert case.store.get_manifest(legacy_ref).integrity.sha256 == original_digest


def test_zero_confirmed_treatment_receipt_does_not_emit_an_effect_estimate(
    study: tuple[Path, StudyCase],
) -> None:
    """Observed group values remain descriptive when the registered measure reached nobody."""
    root, case = study
    units = tuple(
        row.model_copy(
            update={
                "receipt_status": "not_received",
                "received_at": None,
            }
        )
        for row in case.exposure.units
    )
    exposure = case.exposure.model_copy(update={"first_at": None, "units": units})
    exposure_ref = case.sign("exposure", persist_study_exposure(case.store, exposure))
    outcomes = tuple(
        _return(case, row.model_copy(update={"exposure_ref": exposure_ref})) for row in case.returns
    )
    result = _produce(
        case,
        root,
        "zero-treatment-receipt",
        exposure_ref=exposure_ref,
        outcome_refs=outcomes,
    )

    for window in result.windows:
        assert window.treatment_receipt_bounds == (0, 0)
        assert window.treatment_receipt_unknown_count == 0
        assert window.status == "descriptive_only"
        assert window.mean_difference is None
        assert window.difference_bounds is None
        assert "study_effect_unavailable_at_zero_treatment_receipt" in window.issues
    assert result.first_exposure_at is None
    assert "population_coverage_beyond_registered_assignments" in result.may_not_use_for
    assert "effect_of_receipt_without_separate_identification" in result.may_not_use_for


def test_fresh_analyst_replays_two_windows_and_late_metric_revision(
    study: tuple[Path, StudyCase],
) -> None:
    """Selected archived inputs survive a later independently signed amendment."""
    root, case = study
    opening = _analyst(root, case, case.request, "opening")
    fresh = _analyst(root, case, opening.result_ref, "independent")
    assert fresh == opening
    assert fresh.policy_ref == case.rollout.selected_program_ref
    assert fresh.first_exposure_at is not None
    assert (
        fresh.registration.registered_at
        <= case.exposure.registration_seen_at
        < fresh.first_exposure_at
    )
    assert fresh.first_exposure_at == case.exposure.first_at
    assert fresh.registration_seen_at == case.exposure.registration_seen_at
    assert fresh.exposure_observed_until == case.exposure.observed_until
    assert fresh.exposure_recorded_at == case.exposure.recorded_at
    assert fresh.registration.stopping == case.registration.stopping
    first, second = fresh.windows
    for window, expected in zip(fresh.windows, case.returns, strict=True):
        assert window.outcome_ref is not None
        native = StudyOutcome.model_validate(
            load_core_json_artifact(case.store, window.outcome_ref)
        )
        assert native == expected and (window.start_at, window.end_at) == (
            native.window.start_at,
            native.window.end_at,
        )
        arms = {row.unit_id: row.arm for row in case.registration.assignments}
        treatment = [
            row.lower
            for row in native.units
            if arms[row.unit_id] == "treatment" and row.lower is not None
        ]
        control = [
            row.lower
            for row in native.units
            if arms[row.unit_id] == "comparison" and row.lower is not None
        ]
        assert window.observed_denominator == window.intended_denominator == 14
        assert (window.treatment_count, window.comparison_count) == (len(treatment), len(control))
        assert window.mean_difference == sum(treatment) / len(treatment) - sum(control) / len(
            control
        )
        assert window.status == "confirmatory_eligible" and window.assignment_deviations == 0
    assert first.mean_difference == 0 and first.zero_count == 14
    assert second.mean_difference == 2 and second.zero_count == 0

    witness = case.exposure.model_copy(
        update={
            "observed_until": first.end_at,
            "recorded_at": first.end_at + timedelta(minutes=5),
        }
    )
    witness_ref = case.sign("exposure", persist_study_exposure(case.store, witness))
    first_return = _return(case, case.returns[0].model_copy(update={"exposure_ref": witness_ref}))
    first_review = case.request.model_copy(
        update={
            "known_at": first.end_at + timedelta(minutes=20),
            "exposure_ref": witness_ref,
            "outcome_refs": (first_return, *case.request.outcome_refs[1:]),
        }
    )
    first_review_ref = execute_study_protocol(case.store, first_review, trust=case.trust)
    (root / "first-window-cutoff.request.json").write_text(
        first_review.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )

    changed_metric = fresh.metric.model_copy(
        update={
            "definition_version": "definition-two",
            "definition": "Points calculated using the revised observation rubric.",
        }
    )
    revision = case.registration.model_copy(
        update={
            "revision": 2,
            "previous_registration_ref": fresh.registration_ref,
            "registered_at": first.end_at + timedelta(minutes=5),
            "metric": changed_metric,
            "windows": (case.registration.windows[1],),
        }
    )
    registration_ref = case.sign("registration", persist_study_registration(case.store, revision))
    outcome_ref = _return(
        case,
        case.returns[1].model_copy(
            update={"registration_ref": registration_ref, "metric": changed_metric}
        ),
    )
    amended = _produce(
        case,
        root,
        "amended",
        registration_ref=registration_ref,
        outcome_refs=(outcome_ref,),
    )
    assert amended.registration.previous_registration_ref == opening.registration_ref
    assert amended.metric.metric_id == opening.metric.metric_id
    assert amended.metric.definition_version != opening.metric.definition_version
    assert amended.windows[0].status == "descriptive_only"
    assert "study_registration_not_witnessed_before_first_exposure" in amended.windows[0].issues
    assert "study_observed_exposure_revision_or_scope_mismatch" in amended.windows[0].issues
    assert amended.windows[0].mean_difference == 2
    historical = _analyst(root, case, first_review_ref, "historical-after-amendment")
    assert historical.registration == opening.registration
    assert historical.request == first_review
    retained, unavailable = historical.windows
    assert retained.status == "confirmatory_eligible" and retained.mean_difference == 0
    assert (
        retained.intended_denominator == retained.observed_denominator == retained.zero_count == 14
    )
    assert retained.outcome_ref == first_return
    assert unavailable.status == "unreturned" and unavailable.outcome_ref is None


def test_supported_shape_cannot_hide_wrong_program_clock_or_zero(
    study: tuple[Path, StudyCase],
) -> None:
    """Change deciding evidence while keeping signatures, KPI and counts."""
    root, case = study
    other_arm = next(
        arm
        for arm in case.rollout.arms
        if arm.program_ref is not None and arm.program_ref != case.registration.policy_ref
    )
    assert other_arm.program_ref is not None
    registration = case.registration.model_copy(update={"policy_ref": other_arm.program_ref})
    changed_ref = case.sign("registration", persist_study_registration(case.store, registration))
    wrong_program = _produce(case, root, "wrong-program", registration_ref=changed_ref)
    assert wrong_program.metric.metric_id == case.registration.metric.metric_id
    assert all(
        "selected_rollout_program_or_scope_mismatch" in row.issues for row in wrong_program.windows
    )
    assert all(row.status == "descriptive_only" for row in wrong_program.windows)
    assert all(
        row.reported_policy_ref == case.rollout.selected_program_ref
        for row in wrong_program.windows
    )

    first, second = case.returns
    shifted = first.window.model_copy(
        update={"start_at": first.window.start_at + timedelta(minutes=1)}
    )
    first_shifted = _return(case, first.model_copy(update={"window": shifted}))
    hidden_clock = _produce(
        case,
        root,
        "hidden-window",
        outcome_refs=(first_shifted, case.request.outcome_refs[1]),
    )
    w1, w2 = hidden_clock.windows
    assert w1.reported_window == shifted
    assert (
        w1.status == "descriptive_only"
        and w1.observed_denominator == 14
        and w1.mean_difference == 0
    )
    assert "study_outcome_window_or_cutoff_mismatch" in w1.issues
    assert w2.status == "confirmatory_eligible"

    units = (
        first.units[0].model_copy(update={"unit_id": "unassigned-substitute"}),
        *first.units[1:],
    )
    missing_zero = _return(case, first.model_copy(update={"units": units}))
    concealed_zero = _produce(
        case, root, "hidden-zero", outcome_refs=(missing_zero, case.request.outcome_refs[1])
    )
    w1, w2 = concealed_zero.windows
    assert len(units) == len(first.units) == 14
    assert w1.status == "descriptive_only" and w1.intended_denominator == 14
    assert w1.zero_count == w1.observed_denominator == 13 and w1.mean_difference == 0
    assert "study_intended_outcome_roster_not_returned" in w1.issues
    assert w2.status == "confirmatory_eligible"

    partial_units = (
        *first.units[:-1],
        StudyOutcomeUnit(unit_id=first.units[-1].unit_id, status="missing"),
    )
    partial = _return(case, first.model_copy(update={"units": partial_units}))
    incomplete = _produce(
        case, root, "partial-denominator", outcome_refs=(partial, case.request.outcome_refs[1])
    )
    w1, w2 = incomplete.windows
    assert (w1.intended_denominator, w1.observed_denominator) == (14, 13)
    assert w1.status == "descriptive_only"
    assert "study_outcome_denominator_incomplete" in w1.issues
    assert w2.status == "confirmatory_eligible"

    one_window = _produce(
        case, root, "one-window-only", outcome_refs=(case.request.outcome_refs[0],)
    )
    assert one_window.windows[0].status == "confirmatory_eligible"
    assert one_window.windows[1].status == "unreturned"
    assert one_window.windows[1].mean_difference is None

    empty = _produce(case, root, "unreturned", outcome_refs=())
    assert all(row.status == "unreturned" and row.mean_difference is None for row in empty.windows)

    late_receipt = second.window.start_at + timedelta(minutes=10)
    exposure_units = (
        *case.exposure.units[:-1],
        case.exposure.units[-1].model_copy(
            update={"receipt_status": "received", "received_at": late_receipt}
        ),
    )
    exposed = case.exposure.model_copy(update={"units": exposure_units})
    exposed_ref = case.sign("exposure", persist_study_exposure(case.store, exposed))
    refs = tuple(
        _return(case, row.model_copy(update={"exposure_ref": exposed_ref})) for row in case.returns
    )
    crossed = _produce(
        case, root, "late-control-crossover", exposure_ref=exposed_ref, outcome_refs=refs
    )
    assert crossed.windows[0].status == "confirmatory_eligible"
    assert crossed.windows[1].status == "descriptive_only"
    assert crossed.windows[1].assignment_deviations == 1
    assert "study_assignment_deviation_limit_exceeded" in crossed.windows[1].issues


def test_instrument_replays_native_same_run_held_diagnosis_and_graph(
    study: tuple[Path, StudyCase],
) -> None:
    """Check an eligible IV and a genuine same-run unsuitable IV against the same graph."""
    root, case = study
    first = case.returns[0]
    treatment = case.exposure.units[0]
    assert case.registration.assignments[0].arm == "treatment"
    exposure = case.exposure.model_copy(
        update={
            "units": (
                treatment.model_copy(
                    update={"received_at": first.window.end_at + timedelta(minutes=5)}
                ),
                *case.exposure.units[1:],
            ),
        }
    )
    exposure_ref = case.sign("exposure", persist_study_exposure(case.store, exposure))
    units = (first.units[0].model_copy(update={"upper": Decimal(1)}), *first.units[1:])
    noisy = _return(case, first.model_copy(update={"units": units, "exposure_ref": exposure_ref}))
    second = _return(case, case.returns[1].model_copy(update={"exposure_ref": exposure_ref}))
    diagnosis_request = case.request.model_copy(
        update={"exposure_ref": exposure_ref, "outcome_refs": (noisy, second)}
    )

    graph = CausalGraphModel(
        graph_type=GraphType.DAG,
        nodes=["BAD", "X", "Y", "Z"],
        edges=[
            CausalEdge(src=src, dst=dst, mark_src=EdgeMark.TAIL, mark_dst=EdgeMark.ARROW)
            for src, dst in (("Z", "X"), ("X", "Y"), ("X", "BAD"), ("BAD", "Y"))
        ],
    )
    graph_ref = ArtifactRef.model_validate(
        persist_causal_graph_model(
            ensure_ir_artifact_store(case.store), graph, return_selected_profile=True
        ).model_dump(mode="json")
    )
    bundle = build_default_registry_bundle(case.store).bundle_ref
    registry_ref = artifact_ref_for_manifest(case.store.get_manifest(bundle))
    native = RunContext.start(
        store=case.store, registry_bundle=registry_ref, run_id="study-held-diagnosis"
    )
    native_inputs = (graph_ref, diagnosis_request.registration_ref, exposure_ref, noisy, second)
    for ref in native_inputs:
        native.add_input(ref)
    diagnostic_ref = execute_study_protocol(case.store, diagnosis_request, trust=case.trust)
    native.add_output(diagnostic_ref)
    run_ref = native.finalize()
    diagnostic = read_study_protocol(case.store, diagnostic_ref, trust=case.trust)
    (root / "noisy-diagnosis.output.json").write_text(
        diagnostic.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    assert diagnostic.windows[0].status == "descriptive_only"
    assert diagnostic.windows[0].difference_bounds == (Decimal(0), Decimal("0.125"))
    assert diagnostic.windows[0].mean_difference is None
    assert diagnostic.windows[0].assignment_deviations == 1
    assert "study_outcome_measurement_too_noisy" in diagnostic.windows[0].issues
    assert diagnostic.windows[1].status == "confirmatory_eligible"
    finished = RunManifest.model_validate(load_core_json_artifact(case.store, run_ref)).finished_at
    assert finished is not None
    basis = StudyInstrumentBasis(
        run_ref=run_ref,
        diagnosis_ref=diagnostic.result_ref,
        graph_ref=graph_ref,
        registration_ref=diagnostic.registration_ref,
        window_id=first.window.window_id,
        reviewed_at=finished + timedelta(minutes=1),
        treatment=diagnostic.registration.receipt_field,
        instrument="Z",
        assumptions=(
            StudyInstrumentAssumption(
                property="assignment_independence",
                basis="Separate local delivery signal drawn before cohort events.",
            ),
            StudyInstrumentAssumption(
                property="exclusion",
                basis="Local diagnostic graph and delivery process reviewed for direct outcome routes.",
            ),
            StudyInstrumentAssumption(
                property="monotonicity",
                basis="The local assignment signal creates availability without reducing receipt.",
            ),
            StudyInstrumentAssumption(
                property="stable_receipt",
                basis="Independent receipt witness identifies the recipient before the first window.",
            ),
        ),
        units=tuple(
            StudyInstrumentUnit(
                unit_id=row.unit_id,
                instrument_received=row.arm == "treatment",
                treatment_received=row.arm == "treatment" and row.unit_id != treatment.unit_id,
            )
            for row in diagnostic.registration.assignments
        ),
    )
    basis_ref = case.sign("instrument", persist_study_instrument_basis(case.store, basis))
    request = diagnostic.request.model_copy(
        update={
            "remedy_basis_ref": basis_ref,
            "known_at": max(diagnostic.request.known_at, basis.reviewed_at),
        }
    )
    assessed = _analyst(root, case, request, "instrument-supported")
    assert assessed.remedy is not None and assessed.remedy.status == "candidate"
    assert (assessed.remedy.run_ref, assessed.remedy.diagnosis_ref, assessed.remedy.graph_ref) == (
        run_ref,
        diagnostic.result_ref,
        graph_ref,
    )
    assert assessed.remedy.first_stage_difference == Decimal("0.875")
    assert len(assessed.remedy.assumptions) == 4
    assert assessed.windows[0] == diagnostic.windows[0]

    unsuitable = basis.model_copy(update={"instrument": "BAD"})
    unsuitable_ref = case.sign("instrument", persist_study_instrument_basis(case.store, unsuitable))
    refused = _produce(
        case,
        root,
        "instrument-unsupported",
        exposure_ref=exposure_ref,
        outcome_refs=diagnostic.request.outcome_refs,
        remedy_basis_ref=unsuitable_ref,
        known_at=request.known_at,
    )
    assert refused.remedy is not None and refused.remedy.status == "refused"
    assert refused.remedy.run_ref == assessed.remedy.run_ref
    assert refused.remedy.reasons == ("study_instrument_unsupported_by_selected_graph",)

    borrowed = RunContext.start(
        store=case.store, registry_bundle=registry_ref, run_id="study-without-diagnosis"
    )
    for ref in native_inputs:
        borrowed.add_input(ref)
    other_ref = borrowed.finalize()
    borrowed_finished = RunManifest.model_validate(
        load_core_json_artifact(case.store, other_ref)
    ).finished_at
    assert borrowed_finished is not None
    other_basis = basis.model_copy(
        update={"run_ref": other_ref, "reviewed_at": borrowed_finished + timedelta(minutes=1)}
    )
    other_basis_ref = case.sign(
        "instrument", persist_study_instrument_basis(case.store, other_basis)
    )
    mismatched = _produce(
        case,
        root,
        "instrument-borrowed-run",
        exposure_ref=exposure_ref,
        outcome_refs=diagnostic.request.outcome_refs,
        remedy_basis_ref=other_basis_ref,
        known_at=max(request.known_at, other_basis.reviewed_at),
    )
    assert mismatched.remedy is not None
    assert mismatched.remedy.reasons == ("study_instrument_diagnosis_not_same_run",)
