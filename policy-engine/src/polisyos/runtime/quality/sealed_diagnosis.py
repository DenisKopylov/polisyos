"""Commit, run, and verify a single blinded diagnosis evaluation."""

from __future__ import annotations

import secrets
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, Self

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Verifier,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import content_hash, to_canonical_bytes

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS, InputRef

_VERSION = "1.0"
_OWNER = ProducerInfo(component="polisyos.runtime.quality.sealed_diagnosis", version=_VERSION)
_DESIGN = "runtime.quality.diagnosis_design"
_DESIGN_VERSION = "1.1"
_DESIGN_OWNER = ProducerInfo(
    component="polisyos.runtime.quality.sealed_diagnosis", version=_DESIGN_VERSION
)
_CORPUS = "runtime.quality.diagnosis_blinded_corpus"
_ORACLE = "runtime.quality.diagnosis_sealed_oracle"
_HOLDOUT = "runtime.quality.diagnosis_holdout"
_EVALUATION = "runtime.quality.diagnosis_blind_result"
_ASSESSMENT = "runtime.quality.diagnosis_assessment"
_UNRESOLVED = "diagnosis_unresolved"
_Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][-a-zA-Z0-9_.:]{0,127}$")]
_SHA256 = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
_Cause = Literal[
    "implementation_failure",
    "measurement_change",
    "population_shift",
    "context_change",
    "interference",
]
_Diagnosis = Literal[
    "diagnosis_unresolved",
    "expected_variation",
    "prediction_error",
    "implementation_failure",
    "measurement_change",
    "population_shift",
    "context_change",
    "interference",
    "mixed",
]
_CauseOrder: tuple[_Cause, ...] = (
    "implementation_failure",
    "measurement_change",
    "population_shift",
    "context_change",
    "interference",
)
_NonNegative = Annotated[int, Field(ge=0, strict=True)]
_Positive = Annotated[int, Field(gt=0, strict=True)]
_Ratio = tuple[_NonNegative, _Positive]
_FeatureCount = Annotated[int, Field(ge=0, le=10**10, strict=True)]
_Finite = Annotated[Decimal, Field(allow_inf_nan=False)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class DiagnosisDesign(_Model):
    """Declare the rule and local operating point before a holdout is released."""

    design_id: _Identifier
    profile: _Identifier
    registered_at: AwareDatetime
    rule_version: Literal["o1.evidence_contrast.v1"]
    rule_sha256: _SHA256
    minimum_observations: _Positive
    minimum_unexpected_delta: Annotated[_Finite, Field(gt=0)]
    minimum_holdout_cases: _Positive
    minimum_coverage: _Ratio
    maximum_risk: _Ratio
    abstention_loss: _Ratio
    look_limit: Literal[1]
    development_case_ids: tuple[_Identifier, ...] = ()

    @model_validator(mode="after")
    def _operating_point(self) -> Self:
        if (
            not 0 < Fraction(*self.minimum_coverage) <= 1
            or not 0 <= Fraction(*self.maximum_risk) < 1
            or not 0 < Fraction(*self.abstention_loss) < 1
            or len(set(self.development_case_ids)) != len(self.development_case_ids)
        ):
            raise ValueError("diagnosis_operating_point_invalid")
        return self


class DiagnosisFeatures(_Model):
    """Define the blinded factual comparisons consumed by the predeclared rule."""

    case_id: _Identifier
    predicted: _Finite | None = None
    realized: _Finite | None = None
    observed_count: _FeatureCount
    planned_exposures: _FeatureCount | None = None
    delivered_exposures: _FeatureCount | None = None
    measurement_expected: str | None = None
    measurement_observed: str | None = None
    population_expected: str | None = None
    population_observed: str | None = None
    context_expected: str | None = None
    context_observed: str | None = None
    interference: Annotated[bool, Field(strict=True)] | None = None
    identification_supported: Annotated[bool, Field(strict=True)]


class DiagnosisAnswer(_Model):
    """Carry a typed diagnosis and the complete set of observed contributors."""

    case_id: _Identifier
    classification: _Diagnosis
    contributors: tuple[_Cause, ...] = ()

    @model_validator(mode="after")
    def _cause_set(self) -> Self:
        ordered = tuple(cause for cause in _CauseOrder if cause in self.contributors)
        if (
            self.contributors != ordered
            or (self.classification == "mixed" and len(ordered) < 2)
            or (self.classification in _CauseOrder and ordered != (self.classification,))
            or (self.classification not in (*_CauseOrder, "mixed") and bool(ordered))
        ):
            raise ValueError("diagnosis_cause_set_invalid")
        return self


class DiagnosisFinding(DiagnosisAnswer):
    """Explain missing bases alongside any supported diagnostic finding."""

    delta: _Finite | None = None
    limitations: tuple[str, ...] = ()


class _BlindedCorpus(_Model):
    holdout_id: _Identifier
    samples: tuple[DiagnosisFeatures, ...] = Field(min_length=1, max_length=100_000)


class _OracleLabels(_Model):
    rows: tuple[DiagnosisAnswer, ...] = Field(min_length=1, max_length=100_000)


class _OpaqueOracle(_Model):
    payload_sha256: _SHA256
    nonce_hex: Annotated[str, Field(pattern=r"^[a-f0-9]{24}$")]
    ciphertext_hex: Annotated[str, Field(pattern=r"^[a-f0-9]+$", min_length=32)]


class _Enrollment(_Model):
    design_ref: ArtifactRef
    corpus_ref: ArtifactRef
    oracle_ref: ArtifactRef
    sealed_at: AwareDatetime


class DiagnosisHoldoutTrust(_Model):
    """Pin the eligible design, custody source, and authoritative one-look ledger."""

    design_ref: ArtifactRef
    reviewer_identity: _Identifier
    reviewer_public_key_pem: Annotated[str, Field(min_length=1)]
    journal_path: Path


class DiagnosisHoldoutRequest(_Model):
    """Select an independently signed enrollment for one blinded attempt."""

    enrollment_ref: ArtifactRef


class _StoredEvaluation(_Model):
    request: DiagnosisHoldoutRequest
    holdout_id: _Identifier
    evaluated_at: AwareDatetime
    findings: tuple[DiagnosisFinding, ...]


class DiagnosisHoldoutRead(_StoredEvaluation):
    """Report the selected blind output before independently scoring its outcomes."""

    evaluation_ref: ArtifactRef
    design_ref: ArtifactRef
    corpus_ref: ArtifactRef
    oracle_ref: ArtifactRef
    rule_version: str


class _Assessment(_Model):
    evaluation_ref: ArtifactRef
    assessed_at: AwareDatetime
    denominator: _Positive
    called: _NonNegative
    wrong: _NonNegative
    oracle_unresolved: _NonNegative


class DiagnosisAssessmentRead(_Assessment):
    """Return verified aggregate risk and coverage without exposing oracle labels."""

    assessment_ref: ArtifactRef
    enrollment_ref: ArtifactRef
    design_ref: ArtifactRef
    corpus_ref: ArtifactRef
    oracle_ref: ArtifactRef
    rule_version: str
    coverage: _Ratio
    conditional_risk: _Ratio | None = None
    mean_loss: _Ratio
    baseline_loss: _Ratio
    qualified: bool
    authority_purpose: Literal["local_diagnosis_validation"] = "local_diagnosis_validation"


def diagnose(features: DiagnosisFeatures, design: DiagnosisDesign) -> DiagnosisFinding:
    """Compute the predeclared differential over observed facts and retain missing bases."""
    differences: tuple[tuple[_Cause, bool], ...] = (
        (
            "implementation_failure",
            features.planned_exposures is not None
            and features.delivered_exposures is not None
            and features.planned_exposures != features.delivered_exposures,
        ),
        (
            "measurement_change",
            bool(features.measurement_expected)
            and bool(features.measurement_observed)
            and features.measurement_expected != features.measurement_observed,
        ),
        (
            "population_shift",
            bool(features.population_expected)
            and bool(features.population_observed)
            and features.population_expected != features.population_observed,
        ),
        (
            "context_change",
            bool(features.context_expected)
            and bool(features.context_observed)
            and features.context_expected != features.context_observed,
        ),
        ("interference", features.interference is True),
    )
    missing = {
        "comparison_missing": features.predicted is None or features.realized is None,
        "execution_unestablished": (
            features.planned_exposures is None or features.delivered_exposures is None
        ),
        "measurement_unestablished": not (
            features.measurement_expected and features.measurement_observed
        ),
        "population_unestablished": not (
            features.population_expected and features.population_observed
        ),
        "context_unestablished": not (features.context_expected and features.context_observed),
        "interference_unestablished": features.interference is None,
        "comparison_identification_unestablished": not features.identification_supported,
        "observations_insufficient": features.observed_count < design.minimum_observations,
    }
    causes = tuple(name for name, changed in differences if changed)
    limitations = tuple(name for name, absent in missing.items() if absent)
    delta = (
        features.realized - features.predicted
        if features.realized is not None and features.predicted is not None
        else None
    )
    classification: _Diagnosis = _UNRESOLVED
    if len(causes) > 1:
        classification = "mixed"
    elif causes:
        classification = causes[0]
    elif not limitations and delta is not None:
        classification = (
            "prediction_error"
            if abs(delta) >= design.minimum_unexpected_delta
            else "expected_variation"
        )
    return DiagnosisFinding(
        case_id=features.case_id,
        delta=delta,
        classification=classification,
        contributors=causes,
        limitations=limitations,
    )


def _edges(**selected: ArtifactRef) -> list[InputRef]:
    if any(ref.manifest_profile_sha256 is None for ref in selected.values()):
        raise ValueError("diagnosis_exact_profile_required")
    return [input_ref_from_artifact_ref(ref, role=role) for role, ref in selected.items()]


def _put(
    store: FileSystemCAS,
    model: BaseModel,
    kind: str,
    *,
    omit_unset_fields: tuple[str, ...] = (),
    schema_version: str = _VERSION,
    producer: ProducerInfo = _OWNER,
    **selected: ArtifactRef,
) -> ArtifactRef:
    payload = model.model_dump(mode="json", exclude_none=True)
    for field_name in omit_unset_fields:
        if field_name not in model.model_fields_set:
            payload.pop(field_name, None)
    return store.put_json(
        payload,
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=SchemaInfo(name=kind, version=schema_version),
            producer=producer,
            inputs=_edges(**selected),
        ),
        return_selected_profile=True,
    )


def _read[T: _Model](
    store: FileSystemCAS,
    ref: ArtifactRef,
    kind: str,
    model: type[T],
    *,
    schemas: tuple[tuple[str, ProducerInfo], ...] = ((_VERSION, _OWNER),),
) -> T:
    _edges(selected=ref)
    manifest = store.get_manifest(ref)
    if (
        ref.kind != kind
        or (manifest.artifact_schema, manifest.producer)
        not in tuple(
            (SchemaInfo(name=kind, version=version), producer) for version, producer in schemas
        )
        or not store.verify(ref).ok
    ):
        raise ValueError("diagnosis_artifact_unverified")
    return model.model_validate(load_core_json_artifact(store, ref))


def _verify_lineage(store: FileSystemCAS, ref: ArtifactRef, **selected: ArtifactRef) -> None:
    if list(store.get_manifest(ref).inputs) != _edges(**selected):
        raise ValueError("diagnosis_selected_lineage_mismatch")


def _verify_signature(store: FileSystemCAS, ref: ArtifactRef, trust: DiagnosisHoldoutTrust) -> None:
    verifier = Ed25519Verifier(strict_identity=True)
    key = verifier.load_trusted_key_pem(
        trust.reviewer_public_key_pem.encode(), identity=trust.reviewer_identity
    )
    receipt = store.verify_signature(ref, verifier)
    if (
        not receipt.ok
        or receipt.key_id != key
        or receipt.signer_identity != trust.reviewer_identity
    ):
        raise ValueError("diagnosis_independent_signature_required")


def persist_diagnosis_design(store: FileSystemCAS, design: DiagnosisDesign) -> ArtifactRef:
    """Persist one previously selected, externally pinned design."""
    roster_declared = "development_case_ids" in design.model_fields_set
    return _put(
        store,
        design,
        _DESIGN,
        omit_unset_fields=("development_case_ids",),
        schema_version=_DESIGN_VERSION if roster_declared else _VERSION,
        producer=_DESIGN_OWNER if roster_declared else _OWNER,
    )


def read_diagnosis_design(store: FileSystemCAS, ref: ArtifactRef) -> DiagnosisDesign:
    """Reopen the exact predeclared rule and its local operating point."""
    design = _read(
        store,
        ref,
        _DESIGN,
        DiagnosisDesign,
        schemas=((_VERSION, _OWNER), (_DESIGN_VERSION, _DESIGN_OWNER)),
    )
    schema_version = store.get_manifest(ref).artifact_schema.version
    roster_declared = "development_case_ids" in design.model_fields_set
    if (schema_version == _VERSION and roster_declared) or (
        schema_version == _DESIGN_VERSION and not roster_declared
    ):
        raise ValueError("diagnosis_design_version_roster_mismatch")
    _verify_lineage(store, ref)
    return design


def _oracle_context(design_ref: ArtifactRef, corpus_ref: ArtifactRef) -> bytes:
    return b"diagnosis.oracle.v1\0" + to_canonical_bytes(
        {
            "design": design_ref.model_dump(mode="json"),
            "corpus": corpus_ref.model_dump(mode="json"),
        }
    )


def _inventory(
    design: DiagnosisDesign,
    corpus: _BlindedCorpus,
    labels: _OracleLabels | None = None,
) -> None:
    ids = tuple(row.case_id for row in corpus.samples)
    distinct = set(ids)
    if (
        len(ids) != len(distinct)
        or len(ids) < design.minimum_holdout_cases
        or distinct.intersection(design.development_case_ids)
    ):
        raise ValueError("diagnosis_case_denominator_or_exposure_mismatch")
    if labels is not None and tuple(row.case_id for row in labels.rows) != ids:
        raise ValueError("diagnosis_oracle_membership_mismatch")


def seal_diagnosis_holdout(
    store: FileSystemCAS,
    design_ref: ArtifactRef,
    samples: tuple[DiagnosisFeatures, ...],
    labels: tuple[DiagnosisAnswer, ...],
    *,
    holdout_id: str,
    sealed_at: datetime,
    oracle_key: bytes,
) -> ArtifactRef:
    """Prepare a blind-corpus enrollment for the independent custodian to sign."""
    design = read_diagnosis_design(store, design_ref)
    if sealed_at <= design.registered_at or sealed_at > datetime.now(UTC):
        raise ValueError("diagnosis_enrollment_chronology_invalid")
    corpus = _BlindedCorpus(holdout_id=holdout_id, samples=samples)
    oracle = _OracleLabels(rows=labels)
    _inventory(design, corpus, oracle)
    corpus_ref = _put(store, corpus, _CORPUS, design=design_ref)
    # AES-GCM carries a private random salt as well, so public hashes cannot reveal
    # a small finite label space by exhaustive guessing.
    data = to_canonical_bytes(
        {"salt": secrets.token_hex(32), "labels": oracle.model_dump(mode="json")}
    )
    nonce = secrets.token_bytes(12)
    ciphertext = AESGCM(oracle_key).encrypt(nonce, data, _oracle_context(design_ref, corpus_ref))
    oracle_ref = _put(
        store,
        _OpaqueOracle(
            payload_sha256=content_hash(data),
            nonce_hex=nonce.hex(),
            ciphertext_hex=ciphertext.hex(),
        ),
        _ORACLE,
        design=design_ref,
        corpus=corpus_ref,
    )
    return _put(
        store,
        _Enrollment(
            design_ref=design_ref, corpus_ref=corpus_ref, oracle_ref=oracle_ref, sealed_at=sealed_at
        ),
        _HOLDOUT,
        design=design_ref,
        corpus=corpus_ref,
        oracle=oracle_ref,
    )


def _select(
    store: FileSystemCAS, request: DiagnosisHoldoutRequest, trust: DiagnosisHoldoutTrust
) -> tuple[_Enrollment, DiagnosisDesign, _BlindedCorpus, _OpaqueOracle]:
    enrollment = _read(store, request.enrollment_ref, _HOLDOUT, _Enrollment)
    if artifact_ref_identity_key(enrollment.design_ref) != artifact_ref_identity_key(
        trust.design_ref
    ):
        raise ValueError("diagnosis_preregistration_mismatch")
    _verify_signature(store, request.enrollment_ref, trust)
    _verify_lineage(
        store,
        request.enrollment_ref,
        design=enrollment.design_ref,
        corpus=enrollment.corpus_ref,
        oracle=enrollment.oracle_ref,
    )
    design = read_diagnosis_design(store, enrollment.design_ref)
    if enrollment.sealed_at <= design.registered_at or enrollment.sealed_at > datetime.now(UTC):
        raise ValueError("diagnosis_enrollment_chronology_invalid")
    corpus = _read(store, enrollment.corpus_ref, _CORPUS, _BlindedCorpus)
    oracle = _read(store, enrollment.oracle_ref, _ORACLE, _OpaqueOracle)
    _verify_lineage(store, enrollment.corpus_ref, design=enrollment.design_ref)
    _verify_lineage(
        store, enrollment.oracle_ref, design=enrollment.design_ref, corpus=enrollment.corpus_ref
    )
    _inventory(design, corpus)
    return enrollment, design, corpus, oracle


def _init_journal(path: Path) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS diagnosis_look (
               holdout_id TEXT PRIMARY KEY,
               blinded_subject TEXT NOT NULL UNIQUE,
               evaluation TEXT NOT NULL
            )"""
        )


def _blinded_subject(corpus: _BlindedCorpus) -> str:
    facts = [case.model_dump(mode="json", exclude={"case_id"}) for case in corpus.samples]
    return content_hash(
        to_canonical_bytes(sorted(content_hash(to_canonical_bytes(row)) for row in facts))
    )


def execute_diagnosis_holdout(
    store: FileSystemCAS, request: DiagnosisHoldoutRequest, *, trust: DiagnosisHoldoutTrust
) -> ArtifactRef:
    """Produce the single allowed blind attempt under the custodian's replay ledger."""
    enrollment, design, corpus, _ = _select(store, request, trust)
    blind_subject = _blinded_subject(corpus)
    _init_journal(trust.journal_path)
    with closing(sqlite3.connect(trust.journal_path, timeout=30)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        previous = connection.execute(
            "SELECT evaluation FROM diagnosis_look WHERE holdout_id=? OR blinded_subject=?",
            (corpus.holdout_id, blind_subject),
        ).fetchone()
        if previous is not None:
            raise ValueError("diagnosis_repeated_look")
        evaluated_at = datetime.now(UTC)
        if evaluated_at < enrollment.sealed_at:
            raise ValueError("diagnosis_look_before_seal")
        evaluation = _StoredEvaluation(
            request=request,
            holdout_id=corpus.holdout_id,
            evaluated_at=evaluated_at,
            findings=tuple(diagnose(row, design) for row in corpus.samples),
        )
        ref = _put(
            store,
            evaluation,
            _EVALUATION,
            enrollment=request.enrollment_ref,
            corpus=enrollment.corpus_ref,
        )
        connection.execute(
            "INSERT INTO diagnosis_look(holdout_id, blinded_subject, evaluation) VALUES (?, ?, ?)",
            (corpus.holdout_id, blind_subject, ref.model_dump_json()),
        )
    return ref


def read_diagnosis_holdout(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: DiagnosisHoldoutTrust
) -> DiagnosisHoldoutRead:
    """Reopen the same blind attempt, rechecking exact inputs and original exposure."""
    record = _read(store, ref, _EVALUATION, _StoredEvaluation)
    enrollment, design, corpus, _ = _select(store, record.request, trust)
    _verify_lineage(
        store, ref, enrollment=record.request.enrollment_ref, corpus=enrollment.corpus_ref
    )
    if not trust.journal_path.is_file():
        raise ValueError("diagnosis_original_look_missing")
    with closing(sqlite3.connect(trust.journal_path)) as connection:
        row = connection.execute(
            "SELECT evaluation FROM diagnosis_look WHERE holdout_id=? AND blinded_subject=?",
            (corpus.holdout_id, _blinded_subject(corpus)),
        ).fetchone()
    if (
        row is None
        or artifact_ref_identity_key(ArtifactRef.model_validate_json(row[0]))
        != artifact_ref_identity_key(ref)
        or record.holdout_id != corpus.holdout_id
        or record.evaluated_at < enrollment.sealed_at
        or record.findings != tuple(diagnose(sample, design) for sample in corpus.samples)
    ):
        raise ValueError("diagnosis_original_look_mismatch")
    return DiagnosisHoldoutRead(
        **record.model_dump(mode="python"),
        evaluation_ref=ref,
        design_ref=enrollment.design_ref,
        corpus_ref=enrollment.corpus_ref,
        oracle_ref=enrollment.oracle_ref,
        rule_version=design.rule_version,
    )


def score_diagnosis_holdout(
    store: FileSystemCAS,
    evaluation_ref: ArtifactRef,
    *,
    trust: DiagnosisHoldoutTrust,
    oracle_key: bytes,
    assessed_at: datetime,
) -> ArtifactRef:
    """Score inside the independent custodian's boundary and persist aggregate counts."""
    evaluation = read_diagnosis_holdout(store, evaluation_ref, trust=trust)
    enrollment, design, corpus, opaque = _select(store, evaluation.request, trust)
    if not evaluation.evaluated_at <= assessed_at <= datetime.now(UTC):
        raise ValueError("diagnosis_assessment_chronology_invalid")
    data = AESGCM(oracle_key).decrypt(
        bytes.fromhex(opaque.nonce_hex),
        bytes.fromhex(opaque.ciphertext_hex),
        _oracle_context(enrollment.design_ref, enrollment.corpus_ref),
    )
    if content_hash(data) != opaque.payload_sha256:
        raise ValueError("diagnosis_oracle_commitment_mismatch")

    class SealedPayload(_Model):
        salt: _SHA256
        labels: _OracleLabels

    oracle = SealedPayload.model_validate_json(data).labels
    _inventory(design, corpus, oracle)
    pairs = [
        (prediction, truth)
        for prediction, truth in zip(evaluation.findings, oracle.rows, strict=True)
        if prediction.classification != _UNRESOLVED
    ]
    record = _Assessment(
        evaluation_ref=evaluation_ref,
        assessed_at=assessed_at,
        denominator=len(oracle.rows),
        called=len(pairs),
        wrong=sum(
            (pred.classification, pred.contributors) != (truth.classification, truth.contributors)
            for pred, truth in pairs
        ),
        oracle_unresolved=sum(row.classification == _UNRESOLVED for row in oracle.rows),
    )
    return _put(store, record, _ASSESSMENT, evaluation=evaluation_ref, oracle=enrollment.oracle_ref)


def _ratio(value: Fraction) -> _Ratio:
    return value.numerator, value.denominator


def read_diagnosis_assessment(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: DiagnosisHoldoutTrust
) -> DiagnosisAssessmentRead:
    """Verify the referee's score and operative point without reading protected labels."""
    record = _read(store, ref, _ASSESSMENT, _Assessment)
    _verify_signature(store, ref, trust)
    evaluation = read_diagnosis_holdout(store, record.evaluation_ref, trust=trust)
    _verify_lineage(store, ref, evaluation=record.evaluation_ref, oracle=evaluation.oracle_ref)
    design = read_diagnosis_design(store, evaluation.design_ref)
    if (
        record.denominator != len(evaluation.findings)
        or record.called != sum(row.classification != _UNRESOLVED for row in evaluation.findings)
        or record.wrong > record.called
        or record.oracle_unresolved > record.denominator
        or not evaluation.evaluated_at <= record.assessed_at <= datetime.now(UTC)
    ):
        raise ValueError("diagnosis_assessment_aggregation_mismatch")
    coverage = Fraction(record.called, record.denominator)
    risk = Fraction(record.wrong, record.called) if record.called else None
    baseline = Fraction(*design.abstention_loss)
    loss = (record.wrong + (record.denominator - record.called) * baseline) / record.denominator
    qualified = (
        record.oracle_unresolved > 0
        and record.called < record.denominator
        and coverage >= Fraction(*design.minimum_coverage)
        and risk is not None
        and risk <= Fraction(*design.maximum_risk)
        and loss < baseline
    )
    return DiagnosisAssessmentRead(
        **record.model_dump(mode="python"),
        assessment_ref=ref,
        enrollment_ref=evaluation.request.enrollment_ref,
        design_ref=evaluation.design_ref,
        corpus_ref=evaluation.corpus_ref,
        oracle_ref=evaluation.oracle_ref,
        rule_version=evaluation.rule_version,
        coverage=_ratio(coverage),
        conditional_risk=_ratio(risk) if risk is not None else None,
        mean_loss=_ratio(loss),
        baseline_loss=_ratio(baseline),
        qualified=qualified,
    )
