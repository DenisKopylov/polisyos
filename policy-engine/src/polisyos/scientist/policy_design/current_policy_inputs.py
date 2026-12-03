"""Content-bound local inputs for current-policy reconstruction."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, ClassVar, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    Ed25519Verifier,
    FileSystemCAS,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)

Text = Annotated[str, Field(min_length=1)]
Stage = Literal["intake", "eligibility", "delivery"]


class PolicyComparisonError(ValueError):
    """The local comparison cannot resolve its exact source basis."""


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PolicyInputArtifact(_Record):
    """Base for exact-profile local source payloads."""

    ARTIFACT_KIND: ClassVar[str]
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"
    ARTIFACT_SCHEMA_NAME: ClassVar[str]
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"
    schema_version: Literal["1.0"] = "1.0"


class CurrentPolicyTrust(_Record):
    """The local operator's appointment of the issuer of enacted-edition selections."""

    issuer: Text
    public_key_pem: Text


class PolicyRuleRevision(PolicyInputArtifact):
    """One exact text and its structured, case-scoped rule interpretation."""

    ARTIFACT_KIND = "scientist.current_policy_rule"
    ARTIFACT_SCHEMA_NAME = "polisyos.scientist.policy_design.PolicyRuleRevision"

    case_id: Text
    revision: Text
    title: Text
    text: Text
    eligible_groups: tuple[Text, ...]
    actuation_value: Decimal = Field(ge=0, max_digits=16, decimal_places=8)

    @model_validator(mode="after")
    def _unique_groups(self) -> Self:
        if len(self.eligible_groups) != len(set(self.eligible_groups)):
            raise ValueError("current_policy_rule_duplicate_group")
        return self


class PolicyRuleEdition(_Record):
    """Apply the signed edition's legal and knowledge dates independently."""

    rule_ref: ArtifactRef
    state: Literal["enacted", "draft"]
    adopted_on: date | None = None
    effective_on: date
    effective_until: date | None = None
    known_on: date

    @model_validator(mode="after")
    def _validate_dates(self) -> Self:
        if self.state == "enacted" and (self.adopted_on is None or self.adopted_on > self.known_on):
            raise ValueError("current_policy_enactment_date_invalid")
        if self.state == "draft" and self.adopted_on is not None:
            raise ValueError("current_policy_draft_adoption_conflict")
        if self.effective_until is not None and self.effective_until <= self.effective_on:
            raise ValueError("current_policy_edition_period_invalid")
        return self


class PolicyRuleCatalog(PolicyInputArtifact):
    """A local custodian's signed list of in-scope enacted and candidate editions."""

    ARTIFACT_KIND = "scientist.current_policy_rule_catalog"
    ARTIFACT_SCHEMA_NAME = "polisyos.scientist.policy_design.PolicyRuleCatalog"

    case_id: Text
    editions: tuple[PolicyRuleEdition, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_editions(self) -> Self:
        ids = [str(edition.rule_ref.artifact_id) for edition in self.editions]
        if len(ids) != len(set(ids)):
            raise ValueError("current_policy_catalog_duplicate_rule")
        return self


class PolicySlice(_Record):
    """The joint geographical, population and delivery-channel coordinates of a case."""

    district: Text
    group: Text
    channel: Text


class PolicyPopulationCase(_Record):
    """One stable case in a roster that exists independently of the service journal."""

    case_id: Text
    scope: PolicySlice
    arrived_on: date


class PolicyPopulation(PolicyInputArtifact):
    """Source population from which coverage is measured, including unregistered cases."""

    ARTIFACT_KIND = "scientist.current_policy_population"
    ARTIFACT_SCHEMA_NAME = "polisyos.scientist.policy_design.PolicyPopulation"

    case_id: Text
    revision: Text
    cases: tuple[PolicyPopulationCase, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_cases(self) -> Self:
        if len(self.cases) != len({item.case_id for item in self.cases}):
            raise ValueError("current_policy_population_duplicate_case")
        return self


class PolicyDeliveryRecord(_Record):
    """Observed event dates, where an included empty row differs from missing coverage."""

    case_id: Text
    registered_on: date | None = None
    admitted_on: date | None = None
    completed_on: date | None = None

    @model_validator(mode="after")
    def _ordered_events(self) -> Self:
        dates = (self.registered_on, self.admitted_on, self.completed_on)
        if any(
            following is not None and (preceding is None or following < preceding)
            for preceding, following in zip(dates, dates[1:], strict=False)
        ):
            raise ValueError("current_policy_journal_event_sequence_invalid")
        return self


class PolicyDeliveryJournal(PolicyInputArtifact):
    """A versioned delivery release at an event cutoff and a distinct knowledge date."""

    ARTIFACT_KIND = "scientist.current_policy_delivery_journal"
    ARTIFACT_SCHEMA_NAME = "polisyos.scientist.policy_design.PolicyDeliveryJournal"

    case_id: Text
    revision: Text
    measurement_version: Text
    observed_through: date
    known_on: date
    records: tuple[PolicyDeliveryRecord, ...]

    @model_validator(mode="after")
    def _validate_release(self) -> Self:
        if self.known_on < self.observed_through:
            raise ValueError("current_policy_journal_knowledge_before_cutoff")
        if len(self.records) != len({record.case_id for record in self.records}):
            raise ValueError("current_policy_journal_duplicate_case")
        if any(
            event is not None and event > self.observed_through
            for record in self.records
            for event in (record.registered_on, record.admitted_on, record.completed_on)
        ):
            raise ValueError("current_policy_journal_future_event")
        return self


class PolicyProcessStage(_Record):
    """One expected execution stage and the role responsible for changing it."""

    stage: Stage
    planned_days: int = Field(ge=0, le=3650)
    owner: Text


class PolicyProcess(PolicyInputArtifact):
    """The described procedure and deterministic candidate timing assumptions."""

    ARTIFACT_KIND = "scientist.current_policy_process"
    ARTIFACT_SCHEMA_NAME = "polisyos.scientist.policy_design.PolicyProcess"

    case_id: Text
    revision: Text
    stages: tuple[PolicyProcessStage, ...]
    normative_review_owner: Text

    @model_validator(mode="after")
    def _complete_process(self) -> Self:
        if tuple(stage.stage for stage in self.stages) != ("intake", "eligibility", "delivery"):
            raise ValueError("current_policy_process_stage_sequence_invalid")
        return self


class PolicyMeasurement(PolicyInputArtifact):
    """Versioned count definitions that keep the two denominators separate."""

    ARTIFACT_KIND = "scientist.current_policy_measurement"
    ARTIFACT_SCHEMA_NAME = "polisyos.scientist.policy_design.PolicyMeasurement"

    case_id: Text
    version: Text
    unit: Literal["case"] = "case"
    completion_numerator: Literal["completed_cases"] = "completed_cases"
    completion_denominator: Literal["registered_cases"] = "registered_cases"
    coverage_numerator: Literal["completed_cases"] = "completed_cases"
    coverage_denominator: Literal["source_population"] = "source_population"


def persist_current_policy_input(store: FileSystemCAS, source: PolicyInputArtifact) -> ArtifactRef:
    """Persist one exact source view, including the catalog's immutable edition links."""
    inputs = (
        [
            input_ref_from_artifact_ref(edition.rule_ref, role="policy_edition")
            for edition in source.editions
        ]
        if isinstance(source, PolicyRuleCatalog)
        else None
    )
    return store.put_json(
        source.model_dump(mode="json"),
        PutOptions(
            kind=source.ARTIFACT_KIND,
            media_type=source.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=source.ARTIFACT_SCHEMA_NAME, version="1.0"),
            producer=ProducerInfo(
                component="polisyos.scientist.policy_design.current_policy_inputs", version="1.0"
            ),
            inputs=inputs,
        ),
        return_selected_profile=True,
    )


def load_policy_input[T: PolicyInputArtifact](
    store: FileSystemCAS, kind: type[T], ref: ArtifactRef
) -> T:
    """Resolve a selected CAS input against the exact typed owner profile."""
    if ref.manifest_profile_sha256 is None or ref.kind != kind.ARTIFACT_KIND:
        raise PolicyComparisonError("current_policy_input_profile_mismatch")
    return validate_core_model_json_artifact(kind, store, ref)


def load_current_policy_rule(store: FileSystemCAS, rule_ref: ArtifactRef) -> PolicyRuleRevision:
    """Resolve the exact bytes of a rule's candidate or enacted revision."""
    return load_policy_input(store, PolicyRuleRevision, rule_ref)


def load_current_policy_catalog(
    store: FileSystemCAS, catalog_ref: ArtifactRef, *, trust: CurrentPolicyTrust
) -> PolicyRuleCatalog:
    """Reverify the appointed local issuer and the catalog's exact linked rule scope."""
    catalog = load_policy_input(store, PolicyRuleCatalog, catalog_ref)
    verifier = Ed25519Verifier(strict_identity=True)
    key = verifier.load_trusted_key_pem(trust.public_key_pem.encode(), identity=trust.issuer)
    result = store.verify_signature(catalog_ref, verifier)
    if not result.ok or result.key_id != key or result.signer_identity != trust.issuer:
        raise PolicyComparisonError("current_policy_catalog_signature_unverified")
    for edition in catalog.editions:
        rule = load_current_policy_rule(store, edition.rule_ref)
        if rule.case_id != catalog.case_id:
            raise PolicyComparisonError("current_policy_catalog_rule_scope_mismatch")
    return catalog


def select_current_policy_rule(
    catalog: PolicyRuleCatalog, *, effective_on: date, known_on: date
) -> PolicyRuleEdition | None:
    """Select an enacted edition in force and known at the two declared cutoffs."""
    candidates = [
        edition
        for edition in catalog.editions
        if edition.state == "enacted"
        and edition.known_on <= known_on
        and edition.effective_on <= effective_on
        and (edition.effective_until is None or effective_on < edition.effective_until)
    ]
    if not candidates:
        return None
    ordered = sorted(candidates, key=_edition_order, reverse=True)
    if len(ordered) > 1 and _edition_order(ordered[0]) == _edition_order(ordered[1]):
        raise PolicyComparisonError("current_policy_catalog_ambiguous_effectivity")
    return ordered[0]


def _edition_order(edition: PolicyRuleEdition) -> tuple[date, date, date]:
    return edition.effective_on, edition.adopted_on or date.min, edition.known_on
