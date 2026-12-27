"""Verify the scoped O1 result through the normal producer and fresh reader."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from polisyos.core.artifacts import (
    ArtifactRef,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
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
from polisyos.runtime.quality.sealed_diagnosis import (
    DiagnosisAnswer,
    DiagnosisDesign,
    DiagnosisFeatures,
    DiagnosisHoldoutRequest,
    DiagnosisHoldoutTrust,
    execute_diagnosis_holdout,
    persist_diagnosis_design,
    read_diagnosis_design,
    score_diagnosis_holdout,
    seal_diagnosis_holdout,
)
from polisyos.runtime.quality.study_protocol import read_study_protocol
from tests._helpers.confirmatory_feedback import (
    make_confirmatory_case,
    make_open_diagnosis_assessment,
)
from tests._helpers.institutional_event_intake import InstitutionalTestSigner
from tests._helpers.study_protocol import make_study_case
from tests.unit.runtime.quality.test_rollout_evaluation import _AS_OF, _basis, _profile

if TYPE_CHECKING:
    from pathlib import Path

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
    denominators = visible.denominator_accounting
    assert denominators is not None
    assert denominators.design_ref == visible.as2.design_ref
    study = read_study_protocol(case.store, case.request.protocol_ref, trust=case.trust.protocol)
    window = next(item for item in study.windows if item.window_id == case.request.window_id)
    assert denominators.registration_ref == study.registration_ref
    assert denominators.outcome_ref == window.outcome_ref
    assert denominators.holdout_evaluation_ref == visible.as2.evaluation_ref
    assert denominators.holdout_corpus_ref == visible.as2.corpus_ref
    assert denominators.monitoring_case_id == visible.activation_packet.case_id
    assert denominators.development_roster_established is True
    assert denominators.development_declared_case_count == 0
    assert (
        denominators.monitoring_intended_unit_count >= denominators.monitoring_observed_unit_count
    )
    assert denominators.holdout_case_count == visible.as2.denominator
    assert denominators.development_case_overlap is False
    assert denominators.holdout_case_overlap is False
    assert case.store.get_manifest(visible.result_ref).artifact_schema.version == "1.1"
    return visible


def _produce(case: ConfirmatoryCase) -> ConfirmatoryFeedbackRead:
    ref = execute_confirmatory_feedback(case.store, case.request, trust=case.trust)
    return read_confirmatory_feedback(case.store, ref, trust=case.trust)


@pytest.mark.parametrize("reuse_in", ["development", "holdout", "unestablished"])
def test_case_reuse_or_missing_development_roster_is_not_identified(
    tmp_path: Path, basis: _Basis, reuse_in: Literal["development", "holdout", "unestablished"]
) -> None:
    """Case reuse or a missing development roster keeps authority withheld."""
    case_id = basis.study.registration.case_id
    reviewer = InstitutionalTestSigner(f"confirmatory-case-reuse-{reuse_in}")
    design_fields = {
        "design_id": f"case-reuse-{reuse_in}",
        "profile": "case-reuse-test",
        "registered_at": datetime.now(UTC) - timedelta(minutes=1),
        "rule_version": "o1.evidence_contrast.v1",
        "rule_sha256": "a" * 64,
        "minimum_observations": 4,
        "minimum_unexpected_delta": Decimal(1),
        "minimum_holdout_cases": 4,
        "minimum_coverage": (1, 2),
        "maximum_risk": (1, 5),
        "abstention_loss": (1, 2),
        "look_limit": 1,
    }
    if reuse_in != "unestablished":
        design_fields["development_case_ids"] = (case_id,) if reuse_in == "development" else ()
    design = DiagnosisDesign.model_validate(design_fields)
    design_ref = persist_diagnosis_design(basis.study.store, design)
    design_payload = load_core_json_artifact(basis.study.store, design_ref)
    roster_declared = reuse_in != "unestablished"
    expected_design_version = "1.1" if roster_declared else "1.0"
    design_manifest = basis.study.store.get_manifest(design_ref)
    assert ("development_case_ids" in design_payload) is roster_declared
    assert design_manifest.artifact_schema.version == expected_design_version
    assert design_manifest.producer == ProducerInfo(
        component="polisyos.runtime.quality.sealed_diagnosis",
        version=expected_design_version,
    )
    reopened_design = read_diagnosis_design(basis.study.store, design_ref)
    assert ("development_case_ids" in reopened_design.model_fields_set) is roster_declared
    if reuse_in == "development":
        mislabeled_new_design_ref = basis.study.store.put_json(
            design_payload,
            PutOptions(
                kind="runtime.quality.diagnosis_design",
                media_type="application/json",
                schema=SchemaInfo(name="runtime.quality.diagnosis_design", version="1.0"),
                producer=ProducerInfo(
                    component="polisyos.runtime.quality.sealed_diagnosis", version="1.0"
                ),
            ),
            return_selected_profile=True,
        )
        with pytest.raises(ValueError, match="diagnosis_design_version_roster_mismatch"):
            read_diagnosis_design(basis.study.store, mislabeled_new_design_ref)
        mislabeled_legacy_design_payload = {
            key: value for key, value in design_payload.items() if key != "development_case_ids"
        }
        mislabeled_legacy_design_ref = basis.study.store.put_json(
            mislabeled_legacy_design_payload,
            PutOptions(
                kind="runtime.quality.diagnosis_design",
                media_type="application/json",
                schema=SchemaInfo(name="runtime.quality.diagnosis_design", version="1.1"),
                producer=ProducerInfo(
                    component="polisyos.runtime.quality.sealed_diagnosis", version="1.1"
                ),
            ),
            return_selected_profile=True,
        )
        with pytest.raises(ValueError, match="diagnosis_design_version_roster_mismatch"):
            read_diagnosis_design(basis.study.store, mislabeled_legacy_design_ref)
    trust = DiagnosisHoldoutTrust(
        design_ref=design_ref,
        reviewer_identity=reviewer.identity,
        reviewer_public_key_pem=reviewer.pem,
        journal_path=tmp_path / f"{reuse_in}.sqlite",
    )
    samples = tuple(
        DiagnosisFeatures(
            case_id=(case_id if reuse_in == "holdout" and index == 0 else f"reuse-{index}"),
            predicted=Decimal(1),
            realized=Decimal(0),
            observed_count=8,
            planned_exposures=4,
            delivered_exposures=4,
            measurement_expected="version-one",
            measurement_observed="version-one",
            population_expected="baseline-cohort",
            population_observed="baseline-cohort",
            context_expected="site-environment",
            context_observed="site-environment" if index < 3 else None,
            interference=False,
            identification_supported=True,
        )
        for index in range(4)
    )
    labels = tuple(
        DiagnosisAnswer(
            case_id=sample.case_id,
            classification="prediction_error"
            if sample.context_observed
            else "diagnosis_unresolved",
        )
        for sample in samples
    )
    secret = AESGCM.generate_key(bit_length=256)
    enrollment_ref = reviewer.sign(
        basis.study.store,
        seal_diagnosis_holdout(
            basis.study.store,
            design_ref,
            samples,
            labels,
            holdout_id=design.design_id,
            sealed_at=datetime.now(UTC),
            oracle_key=secret,
        ),
    )
    evaluation_ref = execute_diagnosis_holdout(
        basis.study.store, DiagnosisHoldoutRequest(enrollment_ref=enrollment_ref), trust=trust
    )
    assessment_ref = reviewer.sign(
        basis.study.store,
        score_diagnosis_holdout(
            basis.study.store,
            evaluation_ref,
            trust=trust,
            oracle_key=secret,
            assessed_at=datetime.now(UTC),
        ),
    )
    case = make_confirmatory_case(basis.study, assessment_ref, trust)
    ref = execute_confirmatory_feedback(case.store, case.request, trust=case.trust)
    result = read_confirmatory_feedback(case.store, ref, trust=case.trust)

    assert result.denominator_accounting is not None
    assert result.denominator_accounting.monitoring_case_id == case_id
    assert result.denominator_accounting.development_roster_established is (
        reuse_in != "unestablished"
    )
    assert result.denominator_accounting.development_case_overlap is (reuse_in == "development")
    assert result.denominator_accounting.holdout_case_overlap is (reuse_in == "holdout")
    assert result.causal_basis.identified_comparison == "not_established"
    expected_limitation = (
        f"o1_monitoring_case_reused_for_diagnosis_{reuse_in}"
        if reuse_in != "unestablished"
        else "o1_diagnosis_development_case_denominator_unestablished"
    )
    assert expected_limitation in result.limitations
    assert result.posterior_disposition == "withheld"
    assert result.world_mutated is False

    # Model the old 1.0 result before case separation existed. Its read must
    # recompute current authority and return a withheld projection, not trust
    # the stored green comparison or discard the historical artifact.
    legacy_body = result.model_dump(mode="json", exclude={"result_ref"}, exclude_none=True)
    legacy_body.pop("denominator_accounting")
    legacy_limits = sorted(
        set(result.limitations)
        - {
            "comparison_identification_unestablished",
            expected_limitation,
        }
    )
    legacy_body["classification"] = "prediction_error"
    legacy_body["limitations"] = legacy_limits
    legacy_body["causal_basis"]["identified_comparison"] = "recomputed"
    legacy_body["activation_packet"]["reasons"] = legacy_limits
    legacy_inputs = [
        input_ref_from_artifact_ref(case.request.protocol_ref, role="protocol"),
        input_ref_from_artifact_ref(case.request.event_intake_ref, role="event_intake"),
        input_ref_from_artifact_ref(case.request.outcome_event_ref, role="outcome"),
        input_ref_from_artifact_ref(result.activation_packet.forecast_ref, role="forecast"),
        input_ref_from_artifact_ref(case.request.assessment_ref, role="assessment"),
    ]
    if case.request.context_ref is not None:
        legacy_inputs.append(input_ref_from_artifact_ref(case.request.context_ref, role="context"))
    if case.request.world_ref is not None:
        legacy_inputs.append(input_ref_from_artifact_ref(case.request.world_ref, role="world"))
    legacy_ref = case.store.put_json(
        legacy_body,
        PutOptions(
            kind=ref.kind,
            media_type=ref.media_type,
            schema=SchemaInfo(name=ref.kind, version="1.0"),
            producer=ProducerInfo(
                component="polisyos.runtime.quality.confirmatory_feedback", version="1.0"
            ),
            inputs=legacy_inputs,
        ),
        return_selected_profile=True,
    )
    legacy = read_confirmatory_feedback(case.store, legacy_ref, trust=case.trust)
    assert legacy.classification == "diagnosis_unresolved"
    assert legacy.causal_basis.identified_comparison == "not_established"
    assert expected_limitation in legacy.limitations
    assert "historical_confirmatory_result_revalidated_under_current_case_separation" in (
        legacy.limitations
    )
    assert legacy.posterior_disposition == "withheld"
    assert legacy.world_mutated is False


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

    unknown_receipt = _produce(
        make_confirmatory_case(basis.study, basis.assessment_ref, basis.trust, delivery="unknown")
    )
    assert unknown_receipt.causal_basis.execution == "not_established"
    assert unknown_receipt.causal_basis.identified_comparison == "not_established"
    assert unknown_receipt.activation_packet.execution_ref is None
    assert "execution_unestablished" in unknown_receipt.limitations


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

    legacy_body = actual.model_dump(mode="json", exclude={"result_ref"}, exclude_none=True)
    legacy_body.pop("denominator_accounting")
    request = actual.request
    legacy_inputs = [
        input_ref_from_artifact_ref(request.protocol_ref, role="protocol"),
        input_ref_from_artifact_ref(request.event_intake_ref, role="event_intake"),
        input_ref_from_artifact_ref(request.outcome_event_ref, role="outcome"),
        input_ref_from_artifact_ref(actual.activation_packet.forecast_ref, role="forecast"),
        input_ref_from_artifact_ref(request.assessment_ref, role="assessment"),
    ]
    if request.context_ref is not None:
        legacy_inputs.append(input_ref_from_artifact_ref(request.context_ref, role="context"))
    if request.world_ref is not None:
        legacy_inputs.append(input_ref_from_artifact_ref(request.world_ref, role="world"))
    legacy_ref = original.store.put_json(
        legacy_body,
        PutOptions(
            kind=actual.result_ref.kind,
            media_type=actual.result_ref.media_type,
            schema=SchemaInfo(name=actual.result_ref.kind, version="1.0"),
            producer=ProducerInfo(
                component="polisyos.runtime.quality.confirmatory_feedback", version="1.0"
            ),
            inputs=legacy_inputs,
        ),
        return_selected_profile=True,
    )
    legacy_read = read_confirmatory_feedback(original.store, legacy_ref, trust=original.trust)
    assert legacy_read.result_ref == legacy_ref
    assert legacy_read.denominator_accounting is not None
    assert legacy_read.denominator_accounting.holdout_case_count == legacy_read.as2.denominator
    assert "historical_confirmatory_denominator_accounting_recomputed" in legacy_read.limitations
