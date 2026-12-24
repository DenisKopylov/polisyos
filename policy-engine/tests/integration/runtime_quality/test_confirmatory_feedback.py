"""Verify the scoped O1 result through the normal producer and fresh reader."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from polisyos.core.artifacts import ArtifactRef, PutOptions
from polisyos.runtime.quality.confirmatory_feedback import (
    ConfirmatoryFeedbackRead,
    ConfirmatoryFeedbackRequest,
    execute_confirmatory_feedback,
    read_confirmatory_feedback,
)
from polisyos.runtime.quality.rollout_evaluation import (
    RolloutEvaluationRequest,
    execute_rollout_evaluation,
)
from tests._helpers.confirmatory_feedback import (
    make_confirmatory_case,
    make_open_diagnosis_assessment,
)
from tests._helpers.study_protocol import make_study_case
from tests.unit.runtime.quality.test_rollout_evaluation import _AS_OF, _basis, _profile

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.runtime.quality.sealed_diagnosis import DiagnosisHoldoutTrust
    from tests._helpers.confirmatory_feedback import ConfirmatoryCase
    from tests._helpers.study_protocol import StudyCase


@dataclass(frozen=True, slots=True)
class _Basis:
    study: StudyCase
    assessment_ref: ArtifactRef
    trust: DiagnosisHoldoutTrust


@pytest.fixture(scope="module")
def basis(tmp_path_factory: pytest.TempPathFactory) -> _Basis:
    """Prepare exact reused rollout, protocol, and independent admission inputs."""
    root = tmp_path_factory.mktemp("o1-inputs")
    store, trajectory_ref, trust = _basis(root)
    rollout_ref = execute_rollout_evaluation(
        store,
        RolloutEvaluationRequest(trajectory_ref=trajectory_ref, as_of=_AS_OF, profile=_profile()),
        trust=trust,
    )
    study = make_study_case(store, rollout_ref=rollout_ref, trajectory_trust=trust.trajectory)
    assessment_ref, diagnosis_trust = make_open_diagnosis_assessment(store, root / "look.sqlite")
    return _Basis(study, assessment_ref, diagnosis_trust)


def _cli(
    root: Path,
    case: ConfirmatoryCase,
    selected: ConfirmatoryFeedbackRequest | ArtifactRef,
    mode: str,
) -> subprocess.CompletedProcess[bytes]:
    trust_path = root / f"{mode}.trust.json"
    selection_path = root / f"{mode}.json"
    trust_path.write_text(case.trust.model_dump_json(), encoding="utf-8")
    selection_path.write_text(selected.model_dump_json(), encoding="utf-8")
    process = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "review-confirmatory-feedback",
            "--cas-root",
            str(case.store.root),
            "--trust",
            str(trust_path),
            "--" + mode,
            str(selection_path),
        ],
        capture_output=True,
        check=False,
    )
    (root / f"{mode}.stderr.txt").write_bytes(process.stderr)
    (root / f"{mode}.stdout.json").write_bytes(process.stdout)
    return process


def _roundtrip(root: Path, case: ConfirmatoryCase) -> ConfirmatoryFeedbackRead:
    root.mkdir()
    produced = _cli(root, case, case.request, "request")
    assert produced.returncode == 0, produced.stderr.decode()
    visible = ConfirmatoryFeedbackRead.model_validate_json(produced.stdout)
    selected = _cli(root, case, visible.result_ref, "read")
    assert selected.returncode == 0, selected.stderr.decode()
    assert selected.stdout == produced.stdout
    assert visible.activation_packet.assessment_ref == case.request.assessment_ref
    assert visible.posterior_disposition == "withheld"
    assert visible.world_mutated is False
    assert "wp_01_02_activation_withheld" in visible.limitations
    return visible


def _produce(case: ConfirmatoryCase) -> ConfirmatoryFeedbackRead:
    ref = execute_confirmatory_feedback(case.store, case.request, trust=case.trust)
    return read_confirmatory_feedback(case.store, ref, trust=case.trust)


def test_same_delta_has_distinct_native_diagnoses(tmp_path: Path, basis: _Basis) -> None:
    """A changed signed measure changes the diagnosis under the same factual outcome."""
    original = make_confirmatory_case(basis.study, basis.assessment_ref, basis.trust)
    changed = make_confirmatory_case(
        basis.study, basis.assessment_ref, basis.trust, changed_measurement=True, prior=original
    )
    prediction = _roundtrip(tmp_path / "forecast", original)
    measurement = _roundtrip(tmp_path / "measurement", changed)
    assert prediction.predicted == measurement.predicted == Decimal(1)
    assert prediction.realized == measurement.realized == Decimal(0)
    assert prediction.delta == measurement.delta == Decimal(-1)
    assert prediction.observed_count == measurement.observed_count == 14
    assert prediction.request.event_intake_ref == measurement.request.event_intake_ref
    assert prediction.request.outcome_event_ref == measurement.request.outcome_event_ref
    assert prediction.classification == "prediction_error"
    assert prediction.causal_basis.identified_comparison == "recomputed"
    assert prediction.causal_basis.as2_assessment == "independently_reconciled"
    assert prediction.as2.denominator == 4
    assert prediction.as2.coverage == (3, 4)
    assert prediction.as2.conditional_risk == (0, 1)
    assert measurement.classification == "measurement_change"
    assert measurement.contributors == ("measurement_change",)
    assert measurement.causal_basis.identified_comparison == "not_established"
    assert "w5_k03_competing_mechanism_contributors" in measurement.limitations


def test_factual_alternatives_and_unresolved_basis_remain_visible(
    tmp_path: Path, basis: _Basis
) -> None:
    """Real execution and composition differences stay distinguishable from missing facts."""
    execution = _produce(
        make_confirmatory_case(basis.study, basis.assessment_ref, basis.trust, delivery="short")
    )
    mixed = _roundtrip(
        tmp_path / "mixed",
        make_confirmatory_case(
            basis.study,
            basis.assessment_ref,
            basis.trust,
            changed_measurement=True,
            delivery="short",
        ),
    )
    population = _produce(
        make_confirmatory_case(
            basis.study, basis.assessment_ref, basis.trust, changed_population=True
        )
    )
    conflict = _produce(
        make_confirmatory_case(
            basis.study, basis.assessment_ref, basis.trust, delivery="conflicting"
        )
    )
    routine = _produce(
        make_confirmatory_case(
            basis.study, basis.assessment_ref, basis.trust, outcome_value=Decimal(1)
        )
    )
    assert execution.classification == "implementation_failure"
    assert mixed.classification == "mixed"
    assert mixed.contributors == ("implementation_failure", "measurement_change")
    assert population.classification == "population_shift"
    assert conflict.classification == "diagnosis_unresolved"
    assert conflict.causal_basis.execution == "not_established"
    assert "execution_unestablished" in conflict.limitations
    assert routine.classification == "expected_variation"
    assert "wp_02_routine_assimilation_withheld" in routine.limitations
    assert execution.delta == mixed.delta == population.delta == conflict.delta == Decimal(-1)
    assert all(
        row.posterior_disposition == "withheld" and not row.world_mutated
        for row in (execution, mixed, population, conflict, routine)
    )


def test_confirmatory_consumer_requires_exact_window_denominator_and_execution(
    basis: _Basis,
) -> None:
    """Replayed CAS evidence cannot promote an incomplete or differently defined outcome."""
    original = make_confirmatory_case(basis.study, basis.assessment_ref, basis.trust)
    missing_window = original.request.model_copy(update={"window_id": "unregistered-window"})
    with pytest.raises(ValueError, match="confirmatory_registered_window_required"):
        execute_confirmatory_feedback(original.store, missing_window, trust=original.trust)

    changed_definition = _produce(
        make_confirmatory_case(
            basis.study,
            basis.assessment_ref,
            basis.trust,
            outcome_definition_version="definition-two",
        )
    )
    assert changed_definition.observed_count == 0
    assert changed_definition.causal_basis.identified_comparison == "not_established"
    assert changed_definition.activation_packet.measured_outcome_ref is None
    assert "o1_qualified_institutional_outcome_unavailable" in changed_definition.limitations

    legacy_definition = _produce(
        make_confirmatory_case(
            basis.study,
            basis.assessment_ref,
            basis.trust,
            omit_outcome_definition_version=True,
        )
    )
    assert legacy_definition.observed_count == 0
    assert legacy_definition.causal_basis.identified_comparison == "not_established"
    assert "o1_qualified_institutional_outcome_unavailable" in legacy_definition.limitations

    changed_denominator = _produce(
        make_confirmatory_case(
            basis.study, basis.assessment_ref, basis.trust, outcome_denominator=13
        )
    )
    assert changed_denominator.observed_count == 13
    assert changed_denominator.causal_basis.measurement == "not_established"
    assert changed_denominator.causal_basis.identified_comparison == "not_established"
    assert changed_denominator.activation_packet.measured_outcome_ref is None

    changed_operation = _produce(
        make_confirmatory_case(
            basis.study,
            basis.assessment_ref,
            basis.trust,
            execution_operation_code="different-operation",
        )
    )
    assert changed_operation.causal_basis.execution == "not_established"
    assert changed_operation.causal_basis.identified_comparison == "not_established"
    assert changed_operation.activation_packet.execution_ref is None


def test_valid_form_cannot_replace_the_selected_producer_or_context(
    tmp_path: Path, basis: _Basis
) -> None:
    """A real signature for different lineage cannot validate the current review."""
    original = make_confirmatory_case(basis.study, basis.assessment_ref, basis.trust)
    wrong_context = make_confirmatory_case(
        basis.study, basis.assessment_ref, basis.trust, changed_measurement=True, prior=original
    )
    substituted = original.request.model_copy(
        update={"context_ref": wrong_context.request.context_ref}
    )
    rejected = _cli(tmp_path, original, substituted, "request")
    assert rejected.returncode != 0
    assert b"confirmatory_context_lineage_mismatch" in rejected.stderr
    rejected_read = _cli(tmp_path, original, basis.assessment_ref, "read")
    assert rejected_read.returncode != 0
    assert b"confirmatory_artifact_unverified" in rejected_read.stderr
    actual = _produce(original)
    manifest = original.store.get_manifest(actual.result_ref)
    changed_body = actual.model_dump(mode="json", exclude={"result_ref"}, exclude_none=True)
    changed_body["realized"] = "99"
    forged = original.store.put_json(
        changed_body,
        PutOptions(
            kind=actual.result_ref.kind,
            media_type=actual.result_ref.media_type,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            inputs=manifest.inputs,
        ),
        return_selected_profile=True,
    )
    rejected_forgery = _cli(tmp_path, original, forged, "read")
    assert rejected_forgery.returncode != 0
    assert b"confirmatory_recomputed_diagnosis_mismatch" in rejected_forgery.stderr
