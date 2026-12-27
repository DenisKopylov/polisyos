"""Retain local scientific objections against an exact governed public record."""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from fractions import Fraction
from typing import TYPE_CHECKING, Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StrictBool,
    model_validator,
)

from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Verifier,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
    read_core_json_artifact_bytes,
    read_core_manifest_profile,
)
from polisyos.ir.governance import ConstraintSpec
from polisyos.runtime.quality.legal_action_applicability import (
    LegalActionTarget,
    LegalActionTrust,
    resolve_current_legal_action,
)
from polisyos.scientist.governance.continuous import (
    GovernanceMonitorEvent,
    GovernedPublicCustodyBinding,
    GovernedPublicRecordError,
    load_lifecycle_bridge_result,
    monitor_event_id,
    persist_governance_monitor_event,
    resolve_governance_monitor_event,
)
from polisyos.scientist.policy_design import check_measured_hard_bound

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path
    from typing import Protocol

    from polisyos.core.artifacts import ArtifactStore, FileSystemCAS, InputRef
    from polisyos.scientist.governance.continuous import GovernedPublicRecordOwner

    class _SignatureCustodyPublication(Protocol):
        """Read back the persisted lifecycle result of a native publisher."""

        @property
        def lifecycle_bridge_result_ref(self) -> ArtifactRef: ...


_RULE = "public-counterexample.coverage.v1"
_SCOPE = "runtime.public_counterexample_scope"
_SUBMISSION = "runtime.public_counterexample_submission"
_REVIEW = "runtime.public_counterexample_review"
_SIGNATURE_REVIEW_ORDER = "runtime.public_counterexample_signature_review_order"
_PRODUCER = ProducerInfo(component=__name__, version="1.0")
_RecordId = Annotated[str, Field(pattern=r"^gpr_[A-Za-z0-9_-]{32}$")]
_Token = Annotated[str, Field(pattern=r"^[a-f0-9]{48}$")]
_Selector = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
_Digest = Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]
_Percent = Annotated[int, Field(strict=True, ge=0, le=100)]
_Count = Annotated[int, Field(strict=True, ge=0, le=4096)]
_Verdict = Literal["accepted", "rejected", "insufficient"]
COUNTEREXAMPLE_LEGAL_PURPOSE = "public_counterexample_review"


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class CounterexampleParticipant(_Record):
    """Exact authenticated participant named by the locally signed scope."""

    issuer: str = Field(min_length=1, max_length=400)
    audience: str = Field(min_length=1, max_length=400)
    subject: str = Field(min_length=1, max_length=400)
    tenant_id: str = Field(min_length=1, max_length=400)
    cell_id: str = Field(min_length=1, max_length=400)


class CounterexampleRecipient(_Record):
    """A public address explicitly selected by the appointed scope."""

    institution: str = Field(min_length=1, max_length=400)
    address: HttpUrl

    @model_validator(mode="after")
    def _qualify(self) -> CounterexampleRecipient:
        if self.address.username is not None or self.address.password is not None:
            raise ValueError("public_counterexample_address_credentials_forbidden")
        return self


class CounterexampleCompetenceScope(_Record):
    """Bind one selected Lex action and a directory to the exact appointed claim."""

    corpus_ref: ArtifactRef
    target: LegalActionTarget
    time_zone: str = Field(min_length=1, max_length=128)
    directory: tuple[CounterexampleRecipient, ...] = Field(min_length=1, max_length=16)
    disclose_route: StrictBool = False

    @model_validator(mode="after")
    def _qualify(self) -> CounterexampleCompetenceScope:
        try:
            ZoneInfo(self.time_zone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("public_counterexample_legal_time_zone_invalid") from exc
        if (
            self.corpus_ref.manifest_profile_sha256 is None
            or self.target.policy_ref.manifest_profile_sha256 is None
            or self.target.scope.purpose != COUNTEREXAMPLE_LEGAL_PURPOSE
            or len({entry.institution for entry in self.directory}) != len(self.directory)
        ):
            raise ValueError("public_counterexample_legal_scope_invalid")
        return self


class PublicCounterexampleScope(_Record):
    """An appointed local custodian's signed public inputs and reviewer designation."""

    purpose: Literal["local_scientific_counterexample"] = "local_scientific_counterexample"
    rule_version: Literal["public-counterexample.coverage.v1"] = _RULE
    binding: GovernedPublicCustodyBinding
    claim_id: str = Field(min_length=1, max_length=400)
    public_document_digest: _Digest
    publication_issuer_id: str
    scope_issuer_id: str
    reviewer_id: str
    reviewer_public_key_pem: str = Field(min_length=1, max_length=4096)
    participant: CounterexampleParticipant | None = None
    measure: _Selector
    territory: _Selector
    cohort: _Selector
    channel: _Selector | None = Field(default=None, exclude_if=lambda value: value is None)
    covered: tuple[StrictBool, ...] = Field(min_length=1, max_length=4096)
    baseline_minimum_percent: _Percent
    permitted_minimum_percents: tuple[_Percent, ...] = Field(min_length=2, max_length=16)
    submission_limit: Annotated[int, Field(strict=True, ge=1, le=128)] = 32
    disclose_signature_review: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    competence: CounterexampleCompetenceScope | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    valid_from: AwareDatetime
    valid_until: AwareDatetime

    @model_validator(mode="after")
    def _qualify(self) -> PublicCounterexampleScope:
        if (
            self.binding.decision_packet_ref.manifest_profile_sha256 is None
            or self.binding.signature_ref.manifest_profile_sha256 is None
            or len({self.publication_issuer_id, self.scope_issuer_id, self.reviewer_id}) != 3
            or not all((self.publication_issuer_id, self.scope_issuer_id, self.reviewer_id))
            or self.valid_from < self.binding.published_at
            or self.valid_from >= self.valid_until
            or self.baseline_minimum_percent not in self.permitted_minimum_percents
            or self.claim_id not in self.binding.affected_claim_ids
            or (
                self.participant is not None
                and self.participant.subject
                in {self.publication_issuer_id, self.scope_issuer_id, self.reviewer_id}
            )
            or tuple(sorted(set(self.permitted_minimum_percents)))
            != self.permitted_minimum_percents
        ):
            raise ValueError("public_counterexample_scope_invalid")
        if self.competence is not None:
            target = self.competence.target
            if (target.step_id, target.scope.territory, target.scope.population) != (
                self.measure,
                self.territory,
                self.cohort,
            ):
                raise ValueError("public_counterexample_legal_scope_not_selected")
        return self


class PublicCounterexampleInput(_Record):
    """A public participant's bounded input and optional reproduced measurement."""

    territory: _Selector
    cohort: _Selector
    minimum_percent: _Percent
    reproduced_count: _Count | None = None
    reproduced_population: _Count | None = None

    @model_validator(mode="after")
    def _qualify(self) -> PublicCounterexampleInput:
        if (self.reproduced_count is None) != (self.reproduced_population is None) or (
            self.reproduced_count is not None
            and self.reproduced_population is not None
            and not self.reproduced_count <= self.reproduced_population
        ):
            raise ValueError("public_counterexample_measurement_invalid")
        return self


class PublicCounterexampleView(_Record):
    """Only the approved public controls and no private packet locators."""

    record_id: _RecordId
    measure: _Selector
    territory: _Selector
    cohort: _Selector
    channel: _Selector | None = Field(default=None, exclude_if=lambda value: value is None)
    baseline_minimum_percent: _Percent
    permitted_minimum_percents: tuple[_Percent, ...]
    covered_count: _Count
    population: _Count


class PublicCounterexampleCommand(_Record):
    """Version-bound values for one authenticated local candidate submission."""

    record_id: _RecordId
    public_document_digest: _Digest
    candidate: PublicCounterexampleInput


class PublicCounterexampleSignatureReviewStatus(_Record):
    """Receipt-bound projection of the exact publisher's advisory action."""

    claim_handle: Annotated[str, Field(pattern=r"^gph_[A-Za-z0-9_-]{32}$")]
    disposition: Literal["review_required"] = "review_required"
    directed_at: AwareDatetime


class PublicCounterexampleCompetenceStatus(_Record):
    """A time-bounded public route lookup with no power to submit an appeal."""

    authority_purpose: Literal["local_appeal_route_only"] = "local_appeal_route_only"
    status: Literal["available", "unavailable", "contested", "withheld"]
    reason: Literal[
        "verified_local_recipient",
        "competence_evidence_unavailable",
        "legal_issuer_delegation_expired",
        "route_address_unavailable",
        "legal_acts_conflict",
        "legal_action_interpretation_contested",
        "competence_evidence_contested",
        "route_disclosure_not_approved",
    ]
    as_of: date
    observed_at: AwareDatetime
    recipient: CounterexampleRecipient | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _qualify(self) -> PublicCounterexampleCompetenceStatus:
        reasons = {
            "available": {"verified_local_recipient"},
            "unavailable": {
                "competence_evidence_unavailable",
                "legal_issuer_delegation_expired",
                "route_address_unavailable",
            },
            "contested": {
                "legal_acts_conflict",
                "legal_action_interpretation_contested",
                "competence_evidence_contested",
            },
            "withheld": {"route_disclosure_not_approved"},
        }
        if self.reason not in reasons[self.status] or (
            (self.status == "available") != (self.recipient is not None)
        ):
            raise ValueError("public_counterexample_route_status_inconsistent")
        return self


class PublicCounterexampleStatus(_Record):
    """A public scientific assessment without the receipt secret."""

    record_id: _RecordId
    rule_version: Literal["public-counterexample.coverage.v1"] = _RULE
    authority_purpose: Literal["scientific_review_only"] = "scientific_review_only"
    submitted_at: AwareDatetime
    minimum_percent: _Percent
    covered_count: _Count
    population: _Count
    status: Literal["submitted", "accepted", "rejected", "insufficient"]
    reason: str | None = None
    reviewed_at: AwareDatetime | None = None
    signature_review: PublicCounterexampleSignatureReviewStatus | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    competence: PublicCounterexampleCompetenceStatus | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class PublicCounterexampleReceipt(PublicCounterexampleStatus):
    """Possession-bound confirmation for the participant."""

    receipt: _Token


class _Submission(_Record):
    scope_ref: ArtifactRef
    record_id: _RecordId
    receipt_digest: _Digest
    input: PublicCounterexampleInput
    submitted_at: AwareDatetime


class _Review(_Record):
    scope_ref: ArtifactRef
    submission_ref: ArtifactRef
    reviewer_id: str
    required_step: Literal["recompute_selected_coverage_bound"] = (
        "recompute_selected_coverage_bound"
    )
    reviewed_at: AwareDatetime
    verdict: _Verdict
    reason: str


class _SignatureReviewOrder(_Record):
    """An exact scientific result submitted to its publisher for advisory review."""

    authority_purpose: Literal["review_own_signature"] = "review_own_signature"
    rule_version: Literal["public-counterexample.coverage.v1"] = _RULE
    binding: GovernedPublicCustodyBinding
    public_document_digest: _Digest
    claim_id: str
    scope_ref: ArtifactRef
    submission_ref: ArtifactRef
    review_ref: ArtifactRef
    reviewed_at: AwareDatetime
    directed_at: AwareDatetime


class CounterexampleSignatureReview(_Record):
    """Owner-side handles after a published-signature review advisory reaches custody."""

    order_ref: ArtifactRef
    monitor_event_ref: ArtifactRef
    lifecycle_bridge_result_ref: ArtifactRef


class _RetainedSignatureReview(_Record):
    result: CounterexampleSignatureReview
    publisher_public_key_pem: str = Field(min_length=1, max_length=4096)


class PublicCounterexampleUnavailableError(ValueError):
    """The selected route, input, or receipt is unavailable within public scope."""


def _schema(kind: str) -> SchemaInfo:
    return SchemaInfo(name=f"policyos.{kind}", version="1.0")


def _put(
    store: FileSystemCAS,
    kind: str,
    record: BaseModel,
    inputs: Sequence[InputRef] = (),
) -> ArtifactRef:
    return store.put_json(
        record.model_dump(mode="json"),
        PutOptions(
            kind=kind,
            media_type="application/json",
            schema=_schema(kind),
            producer=_PRODUCER,
            inputs=list(inputs),
        ),
        return_selected_profile=True,
    )


def _load[T: BaseModel](
    store: FileSystemCAS,
    ref: ArtifactRef,
    kind: str,
    model: type[T],
) -> T:
    if ref.kind != kind or ref.manifest_profile_sha256 is None:
        raise PublicCounterexampleUnavailableError(
            "public_counterexample_exact_artifact_unavailable"
        )
    manifest, _ = read_core_manifest_profile(store, ref)
    if manifest.artifact_schema != _schema(kind) or manifest.producer != _PRODUCER:
        raise PublicCounterexampleUnavailableError(
            "public_counterexample_exact_artifact_unavailable"
        )
    return model.model_validate_json(read_core_json_artifact_bytes(store, ref))


def retain_public_counterexample_scope(
    store: FileSystemCAS,
    scope: PublicCounterexampleScope,
) -> ArtifactRef:
    """Persist exact scope bytes for signing by the configured scope authority."""
    scope = PublicCounterexampleScope.model_validate(scope)
    return _put(store, _SCOPE, scope, _scope_inputs(scope))


def _scope_inputs(scope: PublicCounterexampleScope) -> list[InputRef]:
    inputs = [
        input_ref_from_artifact_ref(scope.binding.decision_packet_ref, role="published_packet"),
        input_ref_from_artifact_ref(scope.binding.signature_ref, role="public_signature"),
    ]
    if scope.competence is not None:
        inputs.extend(
            [
                input_ref_from_artifact_ref(scope.competence.corpus_ref, role="legal_corpus"),
                input_ref_from_artifact_ref(
                    scope.competence.target.policy_ref, role="published_claim_policy"
                ),
            ]
        )
    return inputs


def _review_inputs(scope_ref: ArtifactRef, submission_ref: ArtifactRef) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(scope_ref, role="public_scope"),
        input_ref_from_artifact_ref(submission_ref, role="participant_submission"),
    ]


def _matches_released_observation(scope: PublicCounterexampleScope, local: object) -> bool:
    if not isinstance(local, dict) or scope.competence is None or scope.channel is None:
        return False
    source = local.get("source")
    if not isinstance(source, dict) or source.get("status") != "observed":
        return False
    completed, population = source.get("completed_cases"), source.get("population_cases")
    return (
        type(completed) is int
        and type(population) is int
        and (completed, population) == (sum(scope.covered), len(scope.covered))
        and source.get("coordinates")
        == {
            "district": scope.territory,
            "group": scope.cohort,
            "channel": scope.channel,
        }
    )


def _key(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode()).hexdigest()


def _approval(
    store: FileSystemCAS,
    ref: ArtifactRef,
    *,
    identity: str,
    pem: str,
) -> str:
    verifier = Ed25519Verifier(strict_identity=True)
    key_id = verifier.load_trusted_key_pem(pem.encode(), identity=identity)
    signature = store.verify_signature(ref, verifier)
    if not signature.ok or signature.key_id != key_id or signature.signer_identity != identity:
        raise PublicCounterexampleUnavailableError("public_counterexample_signature_unavailable")
    return key_id


def _assess(
    scope: PublicCounterexampleScope,
    submission: _Submission,
) -> tuple[_Verdict, str]:
    requested = submission.input
    if requested.reproduced_count is None:
        return "insufficient", "participant_measurement_unavailable"
    count, population = sum(scope.covered), len(scope.covered)
    if (requested.reproduced_count, requested.reproduced_population) != (count, population):
        return "rejected", "participant_measurement_differs"
    percent_digits = tuple(int(digit) for digit in str(requested.minimum_percent))
    condition = ConstraintSpec(
        constraint_id="minimum_coverage",
        value=Decimal((0, percent_digits, -2)),
        slot_id="public.coverage",
        operator=">=",
    )
    bound = check_measured_hard_bound(
        condition,
        condition,
        {"public.coverage": Fraction(count, population)},
        group_matches=True,
    )
    if bound.status == "violated":
        return "accepted", "signed_measurement_below_selected_bound"
    return "rejected", "selected_bound_satisfied"


@dataclass(frozen=True, slots=True)
class PublicCounterexampleOwner:
    """Compose one locally appointed scope with live publication and immutable events."""

    publication: GovernedPublicRecordOwner
    store: FileSystemCAS
    journal_path: Path
    scope_ref: ArtifactRef
    scope_issuer_id: str
    scope_issuer_public_key_pem: str
    clock: Callable[[], datetime]
    competence_trust: LegalActionTrust | None = None

    def _scope(
        self,
        record_id: str,
    ) -> tuple[PublicCounterexampleScope, datetime, frozenset[str]]:
        now = self.clock()
        if now.utcoffset() is None:
            raise PublicCounterexampleUnavailableError("public_counterexample_clock_unavailable")
        now = now.astimezone(UTC)
        try:
            scope = _load(self.store, self.scope_ref, _SCOPE, PublicCounterexampleScope)
            if (
                scope.binding.record_id != record_id
                or scope.scope_issuer_id != self.scope_issuer_id
                or not scope.valid_from <= now < scope.valid_until
                or list(self.store.get_manifest(self.scope_ref).inputs) != _scope_inputs(scope)
            ):
                raise PublicCounterexampleUnavailableError(
                    "public_counterexample_scope_unavailable"
                )
            scope_key = _approval(
                self.store,
                self.scope_ref,
                identity=self.scope_issuer_id,
                pem=self.scope_issuer_public_key_pem,
            )
            binding = self.publication.resolve_selected_custody_binding(record_id)
            result = self.publication.verify(record_id)
        except (GovernedPublicRecordError, KeyError, OSError, ValueError) as exc:
            raise PublicCounterexampleUnavailableError(
                "public_counterexample_scope_unavailable"
            ) from exc
        record = result.promoted_record
        document = result.public_document
        if (
            result.report_authentication != "verified"
            or result.report_key_status != "trusted"
            or record is None
            or result.public_document_digest != scope.public_document_digest
            or result.issuer_id != scope.publication_issuer_id
            or scope_key == record.signing_key_id
            or binding != scope.binding
            or (
                document is not None
                and "local_data_only" in document
                and not _matches_released_observation(scope, document["local_data_only"])
            )
        ):
            raise PublicCounterexampleUnavailableError("public_counterexample_scope_unavailable")
        return scope, now, frozenset({scope_key, record.signing_key_id})

    def _competence(
        self, scope: PublicCounterexampleScope, now: datetime
    ) -> PublicCounterexampleCompetenceStatus | None:
        selected = scope.competence
        if selected is None:
            return None
        day = now.astimezone(ZoneInfo(selected.time_zone)).date()
        if not selected.disclose_route:
            return PublicCounterexampleCompetenceStatus(
                status="withheld",
                reason="route_disclosure_not_approved",
                as_of=day,
                observed_at=now,
            )
        unavailable = PublicCounterexampleCompetenceStatus(
            status="unavailable",
            reason="competence_evidence_unavailable",
            as_of=day,
            observed_at=now,
        )
        if self.competence_trust is None:
            return unavailable
        try:
            self.publication.resolve_public_claim_handle(
                scope.binding.record_id,
                claim_id=scope.claim_id,
                public_document_digest=scope.public_document_digest,
                evidence_ref=selected.target.policy_ref,
            )
            action = resolve_current_legal_action(
                self.store,
                corpus_ref=selected.corpus_ref,
                target=selected.target,
                as_of=day,
                known_at=now,
                trust=self.competence_trust,
            )
        except (GovernedPublicRecordError, KeyError, OSError, TypeError, ValueError):
            return unavailable
        if action.status == "contested":
            reason: Literal[
                "legal_acts_conflict",
                "legal_action_interpretation_contested",
                "competence_evidence_contested",
            ] = "competence_evidence_contested"
            if action.reason == "legal_acts_conflict":
                reason = "legal_acts_conflict"
            elif action.reason == "legal_action_interpretation_contested":
                reason = "legal_action_interpretation_contested"
            return PublicCounterexampleCompetenceStatus(
                status="contested", reason=reason, as_of=day, observed_at=now
            )
        if action.status != "admissible" or action.competence_status != "verified":
            if action.reason == "legal_issuer_delegation_expired":
                return unavailable.model_copy(update={"reason": "legal_issuer_delegation_expired"})
            return unavailable
        recipient = next(
            (entry for entry in selected.directory if entry.institution == action.external_owner),
            None,
        )
        if recipient is None:
            return unavailable.model_copy(update={"reason": "route_address_unavailable"})
        return PublicCounterexampleCompetenceStatus(
            status="available",
            reason="verified_local_recipient",
            as_of=day,
            observed_at=now,
            recipient=recipient,
        )

    def _require_competence(self, scope: PublicCounterexampleScope, now: datetime) -> None:
        if scope.competence is not None:
            result = self._competence(scope, now)
            if result is None or result.status != "available":
                raise PublicCounterexampleUnavailableError(
                    "public_counterexample_competence_unavailable"
                )

    def _connection(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.journal_path, timeout=10)
        try:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS counterexample_events (
                    receipt_digest TEXT NOT NULL,
                    event_kind TEXT NOT NULL CHECK (event_kind IN ('submission', 'review')),
                    exact_ref TEXT NOT NULL,
                    PRIMARY KEY (receipt_digest, event_kind)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS counterexample_signature_reviews (
                    receipt_digest TEXT NOT NULL PRIMARY KEY,
                    exact_result TEXT NOT NULL
                )
                """
            )
        except BaseException:
            connection.close()
            raise
        return connection

    def _append(self, digest: str, kind: str, ref: ArtifactRef) -> None:
        with closing(self._connection()) as connection, connection:
            connection.execute(
                "INSERT OR IGNORE INTO counterexample_events VALUES (?, ?, ?)",
                (digest, kind, ref.model_dump_json()),
            )
            retained = self._event(connection, digest, kind)
            if retained != ref:
                raise PublicCounterexampleUnavailableError(
                    "public_counterexample_conflicting_event"
                )

    @staticmethod
    def _event(connection: sqlite3.Connection, digest: str, kind: str) -> ArtifactRef | None:
        row = connection.execute(
            "SELECT exact_ref FROM counterexample_events WHERE receipt_digest=? AND event_kind=?",
            (digest, kind),
        ).fetchone()
        return None if row is None else ArtifactRef.model_validate_json(row[0])

    def _events(
        self,
        record_id: str,
        receipt: str,
    ) -> tuple[_Submission, ArtifactRef, ArtifactRef | None]:
        if len(receipt) != 48 or any(char not in "0123456789abcdef" for char in receipt):
            raise PublicCounterexampleUnavailableError("public_counterexample_receipt_unavailable")
        digest = _key(receipt)
        with closing(self._connection()) as connection:
            submission_ref = self._event(connection, digest, "submission")
            review_ref = self._event(connection, digest, "review")
        if submission_ref is None:
            raise PublicCounterexampleUnavailableError("public_counterexample_receipt_unavailable")
        submission = _load(self.store, submission_ref, _SUBMISSION, _Submission)
        if (
            submission.record_id != record_id
            or submission.scope_ref != self.scope_ref
            or submission.receipt_digest != digest
            or list(self.store.get_manifest(submission_ref).inputs)
            != [input_ref_from_artifact_ref(self.scope_ref, role="public_scope")]
        ):
            raise PublicCounterexampleUnavailableError("public_counterexample_receipt_unavailable")
        return submission, submission_ref, review_ref

    @staticmethod
    def _admit(
        scope: PublicCounterexampleScope,
        submitted: PublicCounterexampleInput,
    ) -> None:
        if (submitted.territory, submitted.cohort) != (
            scope.territory,
            scope.cohort,
        ) or submitted.minimum_percent not in scope.permitted_minimum_percents:
            raise PublicCounterexampleUnavailableError("public_counterexample_input_unavailable")

    @staticmethod
    def _receipt(
        scope: PublicCounterexampleScope,
        submission: _Submission,
        receipt: str,
        review: _Review | None,
        signature_review: PublicCounterexampleSignatureReviewStatus | None = None,
        competence: PublicCounterexampleCompetenceStatus | None = None,
    ) -> PublicCounterexampleReceipt:
        return PublicCounterexampleReceipt(
            record_id=submission.record_id,
            receipt=receipt,
            submitted_at=submission.submitted_at,
            minimum_percent=submission.input.minimum_percent,
            covered_count=sum(scope.covered),
            population=len(scope.covered),
            status=review.verdict if review is not None else "submitted",
            reason=review.reason if review is not None else None,
            reviewed_at=review.reviewed_at if review is not None else None,
            signature_review=signature_review,
            competence=competence,
        )

    def view(self, record_id: str) -> PublicCounterexampleView:
        """Read only the explicitly appointed controls for this published record."""
        scope, _, _ = self._scope(record_id)
        return PublicCounterexampleView(
            record_id=record_id,
            measure=scope.measure,
            territory=scope.territory,
            cohort=scope.cohort,
            channel=scope.channel,
            baseline_minimum_percent=scope.baseline_minimum_percent,
            permitted_minimum_percents=scope.permitted_minimum_percents,
            covered_count=sum(scope.covered),
            population=len(scope.covered),
        )

    def submit(
        self,
        record_id: str,
        submitted: PublicCounterexampleInput,
    ) -> PublicCounterexampleReceipt:
        """Record a permitted local what-if as a candidate and issue its receipt."""
        scope, now, _ = self._scope(record_id)
        return self._retain_submission(scope, now, submitted)

    def submit_appointed(
        self,
        command: PublicCounterexampleCommand,
        participant: CounterexampleParticipant,
    ) -> PublicCounterexampleReceipt:
        """Submit for the independently appointed participant of this exact scope."""
        scope, now, _ = self._scope(command.record_id)
        if (
            scope.participant != participant
            or scope.public_document_digest != command.public_document_digest
        ):
            raise PublicCounterexampleUnavailableError("public_counterexample_scope_unavailable")
        return self._retain_submission(scope, now, command.candidate)

    def _retain_submission(
        self,
        scope: PublicCounterexampleScope,
        now: datetime,
        submitted: PublicCounterexampleInput,
    ) -> PublicCounterexampleReceipt:
        submitted = PublicCounterexampleInput.model_validate(submitted)
        self._admit(scope, submitted)
        receipt = secrets.token_hex(24)
        submission = _Submission(
            scope_ref=self.scope_ref,
            record_id=scope.binding.record_id,
            receipt_digest=_key(receipt),
            input=submitted,
            submitted_at=now,
        )
        with closing(self._connection()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            (used,) = connection.execute(
                "SELECT count(*) FROM counterexample_events WHERE event_kind='submission'",
            ).fetchone()
            if used >= scope.submission_limit:
                raise PublicCounterexampleUnavailableError("public_counterexample_scope_full")
            ref = _put(
                self.store,
                _SUBMISSION,
                submission,
                [input_ref_from_artifact_ref(self.scope_ref, role="public_scope")],
            )
            connection.execute(
                "INSERT INTO counterexample_events VALUES (?, 'submission', ?)",
                (submission.receipt_digest, ref.model_dump_json()),
            )
        return self._receipt(scope, submission, receipt, None)

    def prepare_review(self, record_id: str, receipt: str) -> ArtifactRef:
        """Recompute the result for the appointed reviewer to inspect and sign."""
        scope, now, _ = self._scope(record_id)
        submission, ref, _ = self._events(record_id, receipt)
        self._admit(scope, submission.input)
        verdict, reason = _assess(scope, submission)
        review = _Review(
            scope_ref=self.scope_ref,
            submission_ref=ref,
            reviewer_id=scope.reviewer_id,
            reviewed_at=now,
            verdict=verdict,
            reason=reason,
        )
        return _put(self.store, _REVIEW, review, _review_inputs(self.scope_ref, ref))

    def _review(
        self,
        scope: PublicCounterexampleScope,
        other_signing_keys: frozenset[str],
        now: datetime,
        submission: _Submission,
        submission_ref: ArtifactRef,
        review_ref: ArtifactRef,
    ) -> _Review:
        review = _load(self.store, review_ref, _REVIEW, _Review)
        key_id = _approval(
            self.store,
            review_ref,
            identity=scope.reviewer_id,
            pem=scope.reviewer_public_key_pem,
        )
        if (
            key_id in other_signing_keys
            or review.reviewer_id != scope.reviewer_id
            or review.scope_ref != self.scope_ref
            or review.submission_ref != submission_ref
            or not scope.valid_from <= submission.submitted_at <= review.reviewed_at <= now
            or (review.verdict, review.reason) != _assess(scope, submission)
            or list(self.store.get_manifest(review_ref).inputs)
            != _review_inputs(self.scope_ref, submission_ref)
        ):
            raise PublicCounterexampleUnavailableError("public_counterexample_review_unavailable")
        return review

    def retain_review(
        self,
        record_id: str,
        receipt: str,
        review_ref: ArtifactRef,
    ) -> PublicCounterexampleReceipt:
        """Append one independently signed versioned review without changing the receipt."""
        scope, now, other_signing_keys = self._scope(record_id)
        submission, ref, _ = self._events(record_id, receipt)
        self._admit(scope, submission.input)
        review = self._review(scope, other_signing_keys, now, submission, ref, review_ref)
        self._append(submission.receipt_digest, "review", review_ref)
        return self._receipt(scope, submission, receipt, review)

    def read(self, record_id: str, receipt: str) -> PublicCounterexampleReceipt:
        """Reopen this participant's receipt and independently verify any review."""
        scope, now, other_signing_keys = self._scope(record_id)
        submission, ref, review_ref = self._events(record_id, receipt)
        self._admit(scope, submission.input)
        review = (
            self._review(scope, other_signing_keys, now, submission, ref, review_ref)
            if review_ref is not None
            else None
        )
        competence = self._competence(scope, now)
        signature_review = None
        if (
            scope.disclose_signature_review
            and review is not None
            and review.verdict == "accepted"
            and (competence is None or competence.status == "available")
        ):
            with closing(self._connection()) as connection:
                retained = self._retained_signature_review(connection, submission.receipt_digest)
            if retained is not None:
                signature_review = self._read_signature_review(record_id, receipt, retained)
        return self._receipt(scope, submission, receipt, review, signature_review, competence)

    def _signature_review_order(
        self, record_id: str, receipt: str, *, directed_at: datetime
    ) -> _SignatureReviewOrder:
        scope, now, other_signing_keys = self._scope(record_id)
        submission, ref, review_ref = self._events(record_id, receipt)
        self._admit(scope, submission.input)
        if review_ref is None:
            raise PublicCounterexampleUnavailableError(
                "public_counterexample_accepted_review_unavailable"
            )
        review = self._review(scope, other_signing_keys, now, submission, ref, review_ref)
        if review.verdict != "accepted":
            raise PublicCounterexampleUnavailableError(
                "public_counterexample_accepted_review_unavailable"
            )
        if directed_at.utcoffset() is None or not review.reviewed_at <= directed_at <= now:
            raise PublicCounterexampleUnavailableError(
                "public_counterexample_signature_review_time_unavailable"
            )
        return _SignatureReviewOrder(
            binding=scope.binding,
            public_document_digest=scope.public_document_digest,
            claim_id=scope.claim_id,
            scope_ref=self.scope_ref,
            submission_ref=ref,
            review_ref=review_ref,
            reviewed_at=review.reviewed_at,
            directed_at=directed_at.astimezone(UTC),
        )

    def prepare_signature_review(
        self, record_id: str, receipt: str, *, directed_at: datetime
    ) -> ArtifactRef:
        """Persist a replayable order for the publisher's separate detached signature."""
        scope, now, _ = self._scope(record_id)
        self._require_competence(scope, now)
        order = self._signature_review_order(record_id, receipt, directed_at=directed_at)
        return _put(
            self.store,
            _SIGNATURE_REVIEW_ORDER,
            order,
            _signature_review_inputs(order),
        )

    def _verify_signature_review_order(
        self,
        record_id: str,
        receipt: str,
        signed_order_ref: ArtifactRef,
        *,
        publisher_public_key_pem: str,
    ) -> _SignatureReviewOrder:
        order = _load(self.store, signed_order_ref, _SIGNATURE_REVIEW_ORDER, _SignatureReviewOrder)
        expected = self._signature_review_order(record_id, receipt, directed_at=order.directed_at)
        if order != expected or list(
            self.store.get_manifest(signed_order_ref).inputs
        ) != _signature_review_inputs(expected):
            raise PublicCounterexampleUnavailableError(
                "public_counterexample_signature_review_order_mismatch"
            )
        publication = self.publication.verify(record_id)
        record = publication.promoted_record
        if (
            publication.report_key_status != "trusted"
            or record is None
            or record.public_document_digest != order.public_document_digest
            or _approval(
                self.store,
                signed_order_ref,
                identity=record.issuer_id,
                pem=publisher_public_key_pem,
            )
            != record.signing_key_id
        ):
            raise PublicCounterexampleUnavailableError(
                "public_counterexample_publication_signer_unavailable"
            )
        return order

    @staticmethod
    def _retained_signature_review(
        connection: sqlite3.Connection, receipt_digest: str
    ) -> _RetainedSignatureReview | None:
        row = connection.execute(
            "SELECT exact_result FROM counterexample_signature_reviews WHERE receipt_digest=?",
            (receipt_digest,),
        ).fetchone()
        return None if row is None else _RetainedSignatureReview.model_validate_json(row[0])

    def _read_signature_review(
        self, record_id: str, receipt: str, retained: _RetainedSignatureReview
    ) -> PublicCounterexampleSignatureReviewStatus:
        result = retained.result
        order = self._verify_signature_review_order(
            record_id,
            receipt,
            result.order_ref,
            publisher_public_key_pem=retained.publisher_public_key_pem,
        )
        _verify_signature_review_bridge(self.publication.store, result, order)
        try:
            handle = self.publication.resolve_public_claim_handle(
                record_id,
                claim_id=order.claim_id,
                public_document_digest=order.public_document_digest,
            )
        except (GovernedPublicRecordError, KeyError, OSError, ValueError) as exc:
            raise PublicCounterexampleUnavailableError(
                "public_counterexample_signature_review_unavailable"
            ) from exc
        return PublicCounterexampleSignatureReviewStatus(
            claim_handle=handle, directed_at=order.directed_at
        )

    def publish_signature_review(
        self,
        record_id: str,
        receipt: str,
        signed_order_ref: ArtifactRef,
        *,
        publisher_public_key_pem: str,
        lifecycle_publisher: Callable[[ArtifactRef], _SignatureCustodyPublication],
    ) -> CounterexampleSignatureReview:
        """Bridge the publisher's verified order and retain an appointed receipt link."""
        order = self._verify_signature_review_order(
            record_id,
            receipt,
            signed_order_ref,
            publisher_public_key_pem=publisher_public_key_pem,
        )
        scope, now, _ = self._scope(record_id)
        self._require_competence(scope, now)
        if not scope.disclose_signature_review:
            return _publish_signature_review(
                self.publication.store, lifecycle_publisher, signed_order_ref, order
            )
        receipt_digest = _key(receipt)
        with closing(self._connection()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            retained = self._retained_signature_review(connection, receipt_digest)
            if retained is not None:
                if retained.result.order_ref != signed_order_ref:
                    raise PublicCounterexampleUnavailableError(
                        "public_counterexample_conflicting_signature_review"
                    )
                _verify_signature_review_bridge(self.publication.store, retained.result, order)
                return retained.result
            result = _publish_signature_review(
                self.publication.store, lifecycle_publisher, signed_order_ref, order
            )
            retained = _RetainedSignatureReview(
                result=result, publisher_public_key_pem=publisher_public_key_pem
            )
            connection.execute(
                "INSERT INTO counterexample_signature_reviews VALUES (?, ?)",
                (receipt_digest, retained.model_dump_json()),
            )
        return result

    def read_appointed(
        self,
        record_id: str,
        participant: CounterexampleParticipant,
        receipt: str | None,
    ) -> PublicCounterexampleView | PublicCounterexampleReceipt:
        """Read the local scope or receipt only for the signed appointment's participant."""
        scope, _, _ = self._scope(record_id)
        if scope.participant != participant:
            raise PublicCounterexampleUnavailableError("public_counterexample_scope_unavailable")
        return self.view(record_id) if receipt is None else self.read(record_id, receipt)


def _signature_review_inputs(order: _SignatureReviewOrder) -> list[InputRef]:
    return [
        *_review_inputs(order.scope_ref, order.submission_ref),
        input_ref_from_artifact_ref(order.review_ref, role="accepted_scientific_review"),
        input_ref_from_artifact_ref(order.binding.signature_ref, role="public_signature"),
    ]


def _signature_review_monitor(
    order_ref: ArtifactRef,
    order: _SignatureReviewOrder,
) -> GovernanceMonitorEvent:
    packet = order.binding.decision_packet_ref
    return GovernanceMonitorEvent(
        event_id=monitor_event_id(
            decision_packet_ref=packet,
            event_type="policy_context_drift",
            reason=f"published_signature_counterexample_review:{order_ref.artifact_id}",
        ),
        decision_packet_ref=packet,
        event_type="policy_context_drift",
        severity="warning",
        scope={"custody_subject": "published_signature"},
        affected_claim_ids=[order.claim_id],
        reason="The publisher requested review of this claim after an accepted counterexample.",
        occurred_at=order.directed_at,
        advisory_posture="review_required",
        metadata={
            "published_signature_custody": "advisory",
            "published_signature_ref": str(order.binding.signature_ref.artifact_id),
            "signature_review_order_ref": order_ref.model_dump(mode="json"),
            "accepted_scientific_review_ref": order.review_ref.model_dump(mode="json"),
            "scientific_reviewed_at": order.reviewed_at.isoformat(),
        },
    )


def _verify_signature_review_bridge(
    store: ArtifactStore,
    result: CounterexampleSignatureReview,
    order: _SignatureReviewOrder,
) -> None:
    event = resolve_governance_monitor_event(store, result.monitor_event_ref)
    ref = result.lifecycle_bridge_result_ref
    bridge = load_lifecycle_bridge_result(store, ref)
    if (
        event.event != _signature_review_monitor(result.order_ref, order)
        or not store.verify(ref).ok
        or bridge.status != "pass"
        or bridge.owner_event_outcome is not None
        or bridge.reissue_packet is not None
        or bridge.decision_packet_ref != order.binding.decision_packet_ref
        or bridge.monitor_event_refs != [event.event_ref]
        or bridge.public_revision_state.affected_claim_ids != [order.claim_id]
        or [(row.claim_id, row.transition) for row in bridge.transition_records]
        != [(order.claim_id, "review_required")]
    ):
        raise PublicCounterexampleUnavailableError(
            "public_counterexample_signature_custody_readback_mismatch"
        )


def _publish_signature_review(
    store: ArtifactStore,
    publisher: Callable[[ArtifactRef], _SignatureCustodyPublication],
    order_ref: ArtifactRef,
    order: _SignatureReviewOrder,
) -> CounterexampleSignatureReview:
    event = persist_governance_monitor_event(store, _signature_review_monitor(order_ref, order))
    result = CounterexampleSignatureReview(
        order_ref=order_ref,
        monitor_event_ref=event.event_ref,
        lifecycle_bridge_result_ref=publisher(event.event_ref).lifecycle_bridge_result_ref,
    )
    _verify_signature_review_bridge(store, result, order)
    return result
