"""Review one finite, local policy package against its selected native inputs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import combinations
from typing import TYPE_CHECKING, Annotated, ClassVar, Literal, Self

import numpy as np
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactOwnershipError,
    ArtifactRef,
    Ed25519Verifier,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    validate_core_model_json_artifact,
)
from polisyos.core.contracts import ExecuteRequest, ProgramGraph, ProgramGraphActuationSelection
from polisyos.fabric import SourceAccessRefusal
from polisyos.foundry.execute import (
    admit_execution_source,
    create_program_graph_actuation_selection,
    get_state_path,
    load_state_snapshot,
)
from polisyos.ir.governance import schedule_range
from polisyos.ir.trinity import load_trinity_bundle_artifact
from polisyos.runtime.quality.design_axes.executed_composition import (
    ExecutedComposition,
    execute_composed_program,
    read_executed_composition,
)
from polisyos.runtime.quality.design_search_portfolio import (
    DesignSearchMetric,
    _checks,
    _measure,
    _prepare,
    read_design_search_portfolio,
)
from polisyos.runtime.quality.legal_action_applicability import (
    LegalActionApplicabilityRead,
    LegalActionScope,
    LegalActionTrust,
    read_legal_action_applicability,
)
from polisyos.runtime.quality.policy_delivery_incidence import read_policy_delivery_capacity
from polisyos.runtime.quality.policy_package_exchange import (
    PackageHolderCapacityProfile,
    PackageHolderCapacityReader,
    PackageHolderExchangeTrust,
)
from polisyos.scientist.policy_design import CurrentPolicyTrust, MeasuredBoundReading

if TYPE_CHECKING:
    from polisyos.core.artifacts import FileSystemCAS, InputRef
    from polisyos.core.contracts import FoundryExecutionInputBasis, StateSnapshotRef
    from polisyos.runtime.quality.design_search_portfolio import _PreparedPortfolio
    from polisyos.runtime.quality.world_model_record import WorldModelRecord

_RULE = "local_selected_package.v1"
_PRODUCER = ProducerInfo(component=__name__, version="1.0")
_MANDATE_KIND = "runtime.quality.policy_package_mandate"
_MANDATE_PRODUCER = ProducerInfo(component=__name__, version="1.0")
_MANDATE_PROFILE_KIND = "runtime.quality.policy_package_mandate_profile"
_MANDATE_PROFILE_PRODUCER = ProducerInfo(component=__name__, version="1.0")
_READER_PRODUCER = ProducerInfo(component=__name__, version="1.0")
_Name = Annotated[str, Field(min_length=1, max_length=128, strict=True)]
_Selection = tuple[str, ...]
_LegalStatus = Literal["admissible", "conditional", "inapplicable", "contested", "unavailable"]
_Status = Literal["admissible", "limited", "contested", "blocked"]
_Count = Annotated[int, Field(ge=0, strict=True)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class PackageMandateSigner(_Record):
    """An independently appointed organization role and its scoped signing key."""

    party_id: _Name
    signer_identity: _Name
    public_key_pem: str = Field(min_length=1)
    scope: LegalActionScope
    measures: _Selection = Field(min_length=1)
    valid_from: date
    valid_until: date
    max_service_slots: _Count
    required_order: tuple[tuple[_Name, _Name], ...] = ()
    holder_capacity: PackageHolderCapacityProfile | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _valid_appointment(self) -> Self:
        if self.valid_from >= self.valid_until or len(set(self.measures)) != len(self.measures):
            raise ValueError("package_mandate_appointment_scope_invalid")
        if len(set(self.required_order)) != len(self.required_order) or any(
            before == after for before, after in self.required_order
        ):
            raise ValueError("package_mandate_appointment_order_invalid")
        return self


class PackageMandateProfile(_Record):
    """Root-signed key and scope roster for the exact independent party roles."""

    profile_id: _Name
    appointments: tuple[PackageMandateSigner, ...] = Field(min_length=2)

    @model_validator(mode="after")
    def _unique_parties(self) -> Self:
        if len({row.party_id for row in self.appointments}) != len(self.appointments):
            raise ValueError("package_mandate_profile_party_ids_must_be_unique")
        if len({row.signer_identity for row in self.appointments}) != len(self.appointments):
            raise ValueError("package_mandate_profile_signer_identities_must_be_unique")
        if len({row.public_key_pem.strip() for row in self.appointments}) != len(self.appointments):
            raise ValueError("package_mandate_profile_signing_keys_must_be_unique")
        holders = [row.holder_capacity for row in self.appointments if row.holder_capacity]
        if holders:
            keys = [
                key for row in holders for key in (row.authority_public_key, row.receipt_public_key)
            ]
            if (
                len(holders) != len(self.appointments)
                or len({row.holder.tenant_id for row in holders}) != len(holders)
                or len(set(keys)) != len(keys)
            ):
                raise ValueError("package_mandate_holder_profiles_must_be_independent")
        return self


class PolicyPackageTrust(_Record):
    """Select the independently pinned design, legal and mandate contexts."""

    search_trust: CurrentPolicyTrust
    legal_trust: LegalActionTrust
    mandate_profile_ref: ArtifactRef | None = None
    mandate_profile_identity: _Name | None = None
    mandate_profile_public_key_pem: str | None = None
    holder_exchange: PackageHolderExchangeTrust | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _complete_mandate_profile(self) -> Self:
        selected = (
            self.mandate_profile_ref,
            self.mandate_profile_identity,
            self.mandate_profile_public_key_pem,
        )
        if any(value is not None for value in selected) and any(
            value is None for value in selected
        ):
            raise ValueError("package_mandate_profile_trust_must_be_complete")
        if self.mandate_profile_ref is not None and (
            self.mandate_profile_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("package_mandate_profile_requires_exact_selected_ref")
        return self


class PolicyPackageMandate(_Record):
    """One signed party grant or withdrawal bound to an exact selected package."""

    record_type: Literal["grant", "withdrawal"]
    mandate_id: _Name
    party_id: _Name
    package_ref: ArtifactRef
    policy_ref: ArtifactRef
    scope: LegalActionScope
    measures: _Selection = ()
    valid_from: date | None = None
    valid_until: date | None = None
    max_service_slots: _Count | None = None
    required_order: tuple[tuple[_Name, _Name], ...] = ()
    basis_refs: tuple[ArtifactRef, ...] = ()
    issued_at: AwareDatetime
    effective_from: date
    withdraws_ref: ArtifactRef | None = None
    holder_capacity_ref: ArtifactRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _valid_record(self) -> Self:
        if self.record_type == "grant":
            if (
                self.withdraws_ref is not None
                or not self.measures
                or self.valid_from is None
                or self.valid_until is None
                or self.valid_from >= self.valid_until
                or self.max_service_slots is None
                or self.effective_from != self.valid_from
            ):
                raise ValueError("package_mandate_grant_scope_invalid")
            if (
                self.holder_capacity_ref is not None
                and self.holder_capacity_ref.manifest_profile_sha256 is None
            ):
                raise ValueError("package_mandate_holder_capacity_requires_exact_selected_ref")
        elif (
            self.withdraws_ref is None
            or self.measures
            or self.valid_from is not None
            or self.valid_until is not None
            or self.max_service_slots is not None
            or self.required_order
            or self.basis_refs
            or self.holder_capacity_ref is not None
        ):
            raise ValueError("package_mandate_withdrawal_scope_invalid")
        if self.issued_at.date() > self.effective_from:
            raise ValueError("package_mandate_effective_date_precedes_issuance")
        if len(set(self.measures)) != len(self.measures):
            raise ValueError("package_mandate_measures_must_be_unique")
        if len(set(self.required_order)) != len(self.required_order) or any(
            before == after for before, after in self.required_order
        ):
            raise ValueError("package_mandate_order_constraints_invalid")
        if len({artifact_ref_identity_key(ref) for ref in self.basis_refs}) != len(self.basis_refs):
            raise ValueError("package_mandate_basis_refs_must_be_unique")
        if self.package_ref.manifest_profile_sha256 is None or (
            self.policy_ref.manifest_profile_sha256 is None
        ):
            raise ValueError("package_mandate_requires_exact_package_and_policy_refs")
        return self


class PolicyPackageReaderRequest(_Record):
    """A party-signed request to read one exact mandated package revision."""

    package_ref: ArtifactRef
    party_id: _Name
    requested_at: AwareDatetime
    expires_at: AwareDatetime
    nonce: _Name

    @model_validator(mode="after")
    def _exact_package(self) -> Self:
        if self.package_ref.manifest_profile_sha256 is None:
            raise ValueError("package_reader_request_requires_exact_package_ref")
        if self.requested_at >= self.expires_at:
            raise ValueError("package_reader_request_expiry_must_follow_issue_time")
        return self


class PolicyPackageMandateRequest(_Record):
    """Append independently signed mandates to one exact prior package read."""

    source_package_ref: ArtifactRef
    mandate_refs: tuple[ArtifactRef, ...] = Field(min_length=1)
    evaluated_at: AwareDatetime

    @model_validator(mode="after")
    def _exact_inputs(self) -> Self:
        if self.source_package_ref.manifest_profile_sha256 is None or any(
            ref.manifest_profile_sha256 is None for ref in self.mandate_refs
        ):
            raise ValueError("package_mandate_request_requires_exact_selected_inputs")
        if len({artifact_ref_identity_key(ref) for ref in self.mandate_refs}) != len(
            self.mandate_refs
        ):
            raise ValueError("package_mandate_request_refs_must_be_unique")
        return self


class PolicyPackageRequest(_Record):
    """Bind one observed L07 program and exact resource and legal review scopes."""

    search_ref: ArtifactRef
    candidate_id: _Name
    model_id: _Name
    legal_refs: dict[_Name, ArtifactRef]
    legal_scope: LegalActionScope
    capacity_ref: ArtifactRef
    channel: _Name
    resource_metric_id: _Name
    as_of: date
    known_at: AwareDatetime
    removed_measures: tuple[_Name, ...] = Field(default=(), max_length=6)

    @model_validator(mode="after")
    def _selected_inputs(self) -> Self:
        refs = (self.search_ref, self.capacity_ref, *self.legal_refs.values())
        if any(ref.manifest_profile_sha256 is None for ref in refs):
            raise ValueError("package_requires_exact_selected_inputs")
        if self.removed_measures != tuple(sorted(set(self.removed_measures))):
            raise ValueError("package_removal_requires_sorted_unique_measures")
        return self


class PackageLegalReading(_Record):
    """One obligation and its recomputed source, exact action, and accountable owner."""

    measure_id: str
    requirement_id: str | None
    source_ref: ArtifactRef | None
    status: _LegalStatus
    reason: str
    external_owner: str | None = None


class PackageArmReading(_Record):
    """Actual selected native execution and all applicable local hard gates."""

    measures: _Selection
    status: _Status
    service_slots_used: _Count | None
    resource_state: Literal["within_limit", "exceeded", "unavailable"]
    hard_bounds: tuple[MeasuredBoundReading, ...]
    unresolved_prerequisites: dict[str, _Selection]
    reasons: tuple[str, ...]
    composition_ref: ArtifactRef | None = None
    active_plan_nodes: _Selection = ()


class PackageInteraction(_Record):
    """Change beyond the independent effects of the selected participant set."""

    measures: _Selection
    additional_service_slots: int | None


class PolicyPackageRead(_Record):
    """Selected package, compared scopes, and the outcome of actually rerunning the residue."""

    result_ref: ArtifactRef
    rule_version: Literal["local_selected_package.v1"] = _RULE
    purpose: Literal["candidate_local_package_review"] = "candidate_local_package_review"
    request: PolicyPackageRequest
    case_id: str
    district: str
    model_population_scope: str
    model_valid_time_scope: str
    model_transaction_time: str
    policy_ref: ArtifactRef
    resource_unit: Literal["service_slot"] = "service_slot"
    resource_reading: Literal["new_native_threshold_crossings"] = "new_native_threshold_crossings"
    capacity_limit: _Count | None
    capacity_limitation: str | None
    legal: tuple[PackageLegalReading, ...]
    baseline: PackageArmReading
    singletons: tuple[PackageArmReading, ...]
    pairs: tuple[PackageArmReading, ...]
    full: PackageArmReading
    residual: PackageArmReading
    held_measures: _Selection
    pairwise_interactions: tuple[PackageInteraction, ...]
    triple_interaction: PackageInteraction | None
    lost_interactions: tuple[PackageInteraction, ...]
    lost_service_slots: _Count | None
    gained_service_slots: _Count | None
    recalculation_required: bool


class PackageMandatePartyReading(_Record):
    """One issuer's active, withdrawn or out-of-scope contribution."""

    party_id: str
    status: Literal["active", "withdrawn", "expired", "out_of_scope"]
    grant_refs: tuple[ArtifactRef, ...]
    withdrawal_refs: tuple[ArtifactRef, ...]
    measures: _Selection
    max_service_slots: _Count | None
    basis_refs: tuple[ArtifactRef, ...]


class PackageMandateReview(_Record):
    """Recomputed intersection of independently signed party scopes."""

    package_ref: ArtifactRef
    policy_ref: ArtifactRef
    evaluated_at: AwareDatetime
    common_scope: LegalActionScope | None
    common_window_from: date | None
    common_window_until: date | None
    joint_stage: _Selection
    joint_status: Literal["admissible", "limited", "blocked"]
    joint_service_slots: _Count | None
    separately_executable: tuple[_Selection, ...]
    parties: tuple[PackageMandatePartyReading, ...]
    reasons: tuple[str, ...]


class PolicyPackageMandatedRead(_Record):
    """Administrative readback of the source package and mandate intersection."""

    result_ref: ArtifactRef
    source_package_ref: ArtifactRef
    mandate_profile_ref: ArtifactRef
    predecessor_ref: ArtifactRef | None
    mandate_refs: tuple[ArtifactRef, ...]
    package: PolicyPackageRead
    mandate_review: PackageMandateReview


class PolicyPackagePartyView(_Record):
    """Role-scoped package projection returned after verifying a signed reader request."""

    result_ref: ArtifactRef
    source_package_ref: ArtifactRef
    mandate_profile_ref: ArtifactRef
    policy_ref: ArtifactRef
    reader_request_ref: ArtifactRef
    evaluated_at: AwareDatetime
    party_id: str
    party_status: Literal["active", "withdrawn", "expired", "out_of_scope"]
    joint_stage: _Selection
    joint_status: Literal["admissible", "limited", "blocked"]
    joint_service_slots: _Count | None
    measures: _Selection
    mandate_refs: tuple[ArtifactRef, ...]
    basis_refs: tuple[ArtifactRef, ...]


class _NativeArm(_Record):
    measures: _Selection
    composition_ref: ArtifactRef | None


class _Receipt(_Record):
    ARTIFACT_KIND: ClassVar[str] = "runtime.quality.policy_package"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.runtime.PolicyPackage"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"

    request: PolicyPackageRequest
    rule_version: Literal["local_selected_package.v1"] = _RULE
    arms: tuple[_NativeArm, ...]


class _MandatedReceipt(_Record):
    ARTIFACT_KIND: ClassVar[str] = "runtime.quality.mandated_policy_package"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.runtime.MandatedPolicyPackage"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"

    source_package_ref: ArtifactRef
    mandate_profile_ref: ArtifactRef
    predecessor_ref: ArtifactRef | None = None
    mandate_refs: tuple[ArtifactRef, ...] = Field(min_length=1)
    evaluated_at: AwareDatetime


class _ReaderRequestReceipt(_Record):
    ARTIFACT_KIND: ClassVar[str] = "runtime.quality.policy_package_reader_request"
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.runtime.PolicyPackageReaderRequest"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"

    request: PolicyPackageReaderRequest


class _MandateProfileReceipt(_Record):
    ARTIFACT_KIND: ClassVar[str] = _MANDATE_PROFILE_KIND
    ARTIFACT_SCHEMA_NAME: ClassVar[str] = "polisyos.runtime.PolicyPackageMandateProfile"
    ARTIFACT_SCHEMA_VERSION: ClassVar[str] = "1.0"
    ARTIFACT_MEDIA_TYPE: ClassVar[str] = "application/json"

    profile: PackageMandateProfile


@dataclass(frozen=True)
class _Basis:
    prepared: _PreparedPortfolio
    world: WorldModelRecord
    case_id: str
    policy_ref: ArtifactRef
    source: FoundryExecutionInputBasis
    metric: DesignSearchMetric
    metrics: tuple[DesignSearchMetric, ...]
    measure_ids: _Selection
    needs: dict[str, _Selection]
    capacity: int | None
    capacity_limitation: str | None
    legal: tuple[PackageLegalReading, ...]


def _exact(left: ArtifactRef, right: ArtifactRef) -> bool:
    return artifact_ref_identity_key(left) == artifact_ref_identity_key(right)


def _inputs(receipt: _Receipt) -> list[InputRef]:
    request = receipt.request
    return [
        input_ref_from_artifact_ref(request.search_ref, role="selected_design_search"),
        input_ref_from_artifact_ref(request.capacity_ref, role="selected_delivery_capacity"),
        *(
            input_ref_from_artifact_ref(ref, role=f"selected_legal_assessment:{name}")
            for name, ref in sorted(request.legal_refs.items())
        ),
        *(
            input_ref_from_artifact_ref(arm.composition_ref, role=f"selected_native_trial:{index}")
            for index, arm in enumerate(receipt.arms)
            if arm.composition_ref is not None
        ),
    ]


def _mandate_inputs(value: PolicyPackageMandate) -> list[InputRef]:
    inputs = [
        input_ref_from_artifact_ref(value.package_ref, role="selected_package_revision"),
        input_ref_from_artifact_ref(value.policy_ref, role="selected_policy_edition"),
        *(
            input_ref_from_artifact_ref(ref, role=f"party_basis:{index}")
            for index, ref in enumerate(value.basis_refs)
        ),
    ]
    if value.withdraws_ref is not None:
        inputs.append(input_ref_from_artifact_ref(value.withdraws_ref, role="withdrawn_mandate"))
    if value.holder_capacity_ref is not None:
        inputs.append(
            input_ref_from_artifact_ref(value.holder_capacity_ref, role="selected_holder_capacity")
        )
    return inputs


def persist_policy_package_mandate_profile(
    store: FileSystemCAS, profile: PackageMandateProfile
) -> ArtifactRef:
    """Persist an appointment roster for a separate configured registrar to sign."""
    receipt = _MandateProfileReceipt(profile=PackageMandateProfile.model_validate(profile))
    return store.put_json(
        receipt.model_dump(mode="json"),
        PutOptions(
            kind=receipt.ARTIFACT_KIND,
            media_type=receipt.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=receipt.ARTIFACT_SCHEMA_NAME, version="1.0"),
            producer=_MANDATE_PROFILE_PRODUCER,
            inputs=[],
        ),
        return_selected_profile=True,
    )


def persist_policy_package_mandate(
    store: FileSystemCAS, value: PolicyPackageMandate
) -> ArtifactRef:
    """Persist a mandate artifact before its independent issuer signs it."""
    value = PolicyPackageMandate.model_validate(value)
    return store.put_json(
        value.model_dump(mode="json"),
        PutOptions(
            kind=_MANDATE_KIND,
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.runtime.PolicyPackageMandate", version="1.0"),
            producer=_MANDATE_PRODUCER,
            inputs=_mandate_inputs(value),
        ),
        return_selected_profile=True,
    )


def persist_policy_package_reader_request(
    store: FileSystemCAS, value: PolicyPackageReaderRequest
) -> ArtifactRef:
    """Persist a party-bound read request before the party signs it."""
    value = PolicyPackageReaderRequest.model_validate(value)
    receipt = _ReaderRequestReceipt(request=value)
    return store.put_json(
        receipt.model_dump(mode="json"),
        PutOptions(
            kind=receipt.ARTIFACT_KIND,
            media_type=receipt.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=receipt.ARTIFACT_SCHEMA_NAME, version="1.0"),
            producer=_READER_PRODUCER,
            inputs=[input_ref_from_artifact_ref(value.package_ref, role="requested_package")],
        ),
        return_selected_profile=True,
    )


def _mandated_inputs(receipt: _MandatedReceipt) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(receipt.source_package_ref, role="selected_source_package"),
        input_ref_from_artifact_ref(receipt.mandate_profile_ref, role="appointed_mandate_profile"),
        *(
            [input_ref_from_artifact_ref(receipt.predecessor_ref, role="prior_mandated_package")]
            if receipt.predecessor_ref is not None
            else []
        ),
        *(
            input_ref_from_artifact_ref(ref, role=f"selected_party_mandate:{index}")
            for index, ref in enumerate(receipt.mandate_refs)
        ),
    ]


def persist_mandated_policy_package(
    store: FileSystemCAS,
    request: PolicyPackageMandateRequest,
    *,
    trust: PolicyPackageTrust,
) -> ArtifactRef:
    """Persist an append-only mandate candidate for the exact selected package revision."""
    request = PolicyPackageMandateRequest.model_validate(request)
    trust = PolicyPackageTrust.model_validate(trust)
    if trust.mandate_profile_ref is None:
        raise ValueError("package_mandate_profile_not_configured")
    _read_mandate_profile(store, trust)
    prior_ref = request.source_package_ref
    predecessor_ref = None
    source_package_ref = prior_ref
    mandate_refs = request.mandate_refs
    if prior_ref.kind == _MandatedReceipt.ARTIFACT_KIND:
        predecessor_ref = prior_ref
        previous = _read_mandated_receipt(store, prior_ref)
        if not _exact(previous.mandate_profile_ref, trust.mandate_profile_ref):
            raise ValueError("mandated_package_appointment_profile_mismatch")
        if request.evaluated_at < previous.evaluated_at:
            raise ValueError("mandated_package_evaluation_time_moved_backwards")
        source_package_ref = previous.source_package_ref
        mandate_refs = (*previous.mandate_refs, *mandate_refs)
    elif prior_ref.kind != _Receipt.ARTIFACT_KIND:
        raise ValueError("package_mandate_requires_selected_policy_package")
    else:
        source = validate_core_model_json_artifact(_Receipt, store, prior_ref)
        manifest = store.get_manifest(prior_ref)
        if manifest.producer != _PRODUCER or list(manifest.inputs) != _inputs(source):
            raise ValueError("package_mandate_source_package_owner_or_inputs_mismatch")
    if len({artifact_ref_identity_key(ref) for ref in mandate_refs}) != len(mandate_refs):
        raise ValueError("mandated_package_history_refs_must_be_unique")
    receipt = _MandatedReceipt(
        source_package_ref=source_package_ref,
        mandate_profile_ref=trust.mandate_profile_ref,
        predecessor_ref=predecessor_ref,
        mandate_refs=mandate_refs,
        evaluated_at=request.evaluated_at,
    )
    return store.put_json(
        receipt.model_dump(mode="json"),
        PutOptions(
            kind=receipt.ARTIFACT_KIND,
            media_type=receipt.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=receipt.ARTIFACT_SCHEMA_NAME, version="1.0"),
            producer=_PRODUCER,
            inputs=_mandated_inputs(receipt),
        ),
        return_selected_profile=True,
    )


def _capacity(
    store: FileSystemCAS, request: PolicyPackageRequest, case_id: str, district: str
) -> tuple[int | None, str | None]:
    try:
        capacity = read_policy_delivery_capacity(store, request.capacity_ref)
    except (KeyError, OSError, ValueError):
        return None, "selected_capacity_unavailable"
    if (capacity.case_id, capacity.district) != (case_id, district):
        return None, "selected_capacity_scope_mismatch"
    matching = [
        row
        for row in capacity.buckets
        if row.channel == request.channel and row.start_on <= request.as_of < row.until_on
    ]
    if len(matching) != 1:
        return None, "selected_capacity_period_or_channel_unavailable"
    return matching[0].available_slots, None


def _legal(
    store: FileSystemCAS,
    request: PolicyPackageRequest,
    policy: ArtifactRef,
    requirements: dict[str, str | None],
    trust: LegalActionTrust,
) -> tuple[PackageLegalReading, ...]:
    reports: dict[tuple[object, ...], LegalActionApplicabilityRead | None] = {}
    readings = []
    for name, requirement in sorted(requirements.items()):
        ref = request.legal_refs.get(name)
        selected = PackageLegalReading(
            measure_id=name,
            requirement_id=requirement,
            source_ref=ref,
            status="unavailable",
            reason="mandatory_scoped_legal_assessment_missing",
        )
        if ref is not None and requirement is not None:
            key = artifact_ref_identity_key(ref)
            if key not in reports:
                try:
                    reports[key] = read_legal_action_applicability(store, ref, trust=trust)
                except (KeyError, OSError, ValueError):
                    reports[key] = None
            report = reports[key]
            if report is not None:
                selected = _legal_reading(request, policy, selected, report)
            else:
                selected = selected.model_copy(
                    update={"reason": "legal_assessment_replay_unavailable"}
                )
        readings.append(selected)
    return tuple(readings)


def _legal_reading(
    request: PolicyPackageRequest,
    policy: ArtifactRef,
    selected: PackageLegalReading,
    report: LegalActionApplicabilityRead,
) -> PackageLegalReading:
    matching = [
        row
        for row in report.actions
        if row.target.step_id == selected.measure_id
        and row.target.requirement_id == selected.requirement_id
        and row.target.scope == request.legal_scope
        and _exact(row.target.policy_ref, policy)
    ]
    if (
        (report.request.as_of, report.request.known_at) != (request.as_of, request.known_at)
        or report.docket_state != "current_in_selected_profile"
        or len(matching) != 1
    ):
        return selected.model_copy(update={"reason": "legal_assessment_binding_mismatch"})
    (found,) = matching
    return selected.model_copy(
        update={
            "status": found.status,
            "reason": found.reason,
            "external_owner": found.external_owner,
        }
    )


def _basis(
    store: FileSystemCAS, request: PolicyPackageRequest, trust: PolicyPackageTrust
) -> _Basis:
    search = read_design_search_portfolio(store, request.search_ref, trust=trust.search_trust)
    ref = search.native_result_refs.get(request.candidate_id, {}).get(request.model_id)
    if ref is None:
        raise ValueError("package_requires_observed_design_search_result")
    source = admit_execution_source(store, ref).basis
    if (
        source is None
        or source.effective_step != 0
        or source.execution_mode != "single_step"
        or source.actuation_selection_ref is not None
    ):
        raise ValueError("package_requires_unselected_native_single_step_basis")
    prepared = _prepare(store, search.request, trust.search_trust)
    world = prepared.worlds[request.model_id]
    metric = next(
        (row for row in search.request.metrics if row.metric_id == request.resource_metric_id),
        None,
    )
    if (
        metric is None
        or metric.threshold is None
        or metric.population_positions
        or request.legal_scope.territory != world.region_or_jurisdiction
        or request.legal_scope.population != world.population_scope
    ):
        raise ValueError("package_scope_or_resource_threshold_not_established")
    model_known = datetime.fromisoformat(world.tx_time_scope)
    if model_known.tzinfo is None or model_known > request.known_at:
        raise ValueError("package_model_not_available_at_knowledge_cut")
    graph = validate_core_model_json_artifact(ProgramGraph, store, source.program_graph_ref)
    if not _exact(graph.ir_ref, source.trinity_bundle_ref):
        raise ValueError("package_graph_policy_source_mismatch")
    bundle = load_trinity_bundle_artifact(ensure_ir_artifact_store(store), graph.ir_ref)
    policy = bundle.policy_spec
    actions = {row.intervention_id: row for row in policy.interventions if row.enabled}
    measure_ids = tuple(sorted(actions))
    if (
        not 2 <= len(actions) <= 6
        or not set(request.removed_measures).union(request.legal_refs) <= actions.keys()
        or any(schedule_range(row.schedule) != (0, 0) for row in actions.values())
        or any(
            row.target_population_type != world.population_scope
            or row.target_region_ids != [world.region_or_jurisdiction]
            for row in actions.values()
        )
        or policy.temporal_constraints
        or policy.composition is not None
        or (policy.global_schedule is not None and schedule_range(policy.global_schedule) != (0, 0))
    ):
        raise ValueError("package_requires_finite_single_step_intervention_scope")
    requirements = {name: row.lex_provision_ref for name, row in actions.items()}
    needs = {name: tuple(sorted(row.execution_prerequisites)) for name, row in actions.items()}
    capacity, limitation = _capacity(
        store, request, prepared.decision.case_id, world.region_or_jurisdiction
    )
    return _Basis(
        prepared=prepared,
        world=world,
        case_id=prepared.decision.case_id,
        policy_ref=graph.ir_ref,
        source=source,
        metric=metric,
        metrics=search.request.metrics,
        measure_ids=measure_ids,
        needs=needs,
        capacity=capacity,
        capacity_limitation=limitation,
        legal=_legal(store, request, graph.ir_ref, requirements, trust.legal_trust),
    )


def _unclosed(needs: dict[str, _Selection], measures: _Selection) -> dict[str, _Selection]:
    selected = set(measures)
    return {
        name: missing
        for name in measures
        if (missing := tuple(item for item in needs[name] if item not in selected))
    }


def _close(needs: dict[str, _Selection], measures: set[str]) -> _Selection:
    remaining = tuple(sorted(measures))
    while missing := _unclosed(needs, remaining):
        remaining = tuple(name for name in remaining if name not in missing)
    return remaining


def _residual(basis: _Basis, request: PolicyPackageRequest) -> _Selection:
    admissible = {row.measure_id for row in basis.legal if row.status == "admissible"}
    return _close(basis.needs, admissible.difference(request.removed_measures))


def _denominator(basis: _Basis, request: PolicyPackageRequest) -> set[_Selection]:
    all_measures = set(basis.measure_ids)
    removed = all_measures.difference(request.removed_measures)
    return {
        (),
        *combinations(basis.measure_ids, 1),
        *combinations(basis.measure_ids, 2),
        basis.measure_ids,
        _close(basis.needs, removed),
        *(_close(basis.needs, removed.difference((name,))) for name in basis.measure_ids),
    }


def _compare_source(
    actual: FoundryExecutionInputBasis, expected: FoundryExecutionInputBasis
) -> bool:
    excluded = {"actuation_selection_ref", "schema_version"}
    return (
        actual.execution_mode == "single_step"
        and actual.effective_step == expected.effective_step
        and actual.effective_seed == expected.effective_seed
        and actual.effective_mode == expected.effective_mode
        and actual.effective_max_steps == expected.effective_max_steps
        and _exact(actual.bound_state_snapshot_ref, expected.bound_state_snapshot_ref)
        and _exact(actual.data_snapshot_ref, expected.data_snapshot_ref)
        and actual.request.model_dump(exclude=excluded)
        == expected.request.model_dump(exclude=excluded)
    )


def _observation(
    store: FileSystemCAS, request: PolicyPackageRequest, basis: _Basis, arm: _NativeArm
) -> tuple[ExecutedComposition, StateSnapshotRef] | None:
    if arm.composition_ref is None:
        return None
    composition = read_executed_composition(store, arm.composition_ref)
    admitted = admit_execution_source(store, composition.result_ref)
    actual = admitted.basis
    snapshot = admitted.simulation_result.state_snapshot_ref
    if (
        composition.candidate_ref != request.candidate_id
        or actual is None
        or actual.actuation_selection_ref is None
        or snapshot is None
        or not _compare_source(actual, basis.source)
        or _unclosed(basis.needs, arm.measures)
        or (
            composition.certificate is not None
            and composition.certificate.coupling_gate.verdict != "valid"
        )
    ):
        raise ValueError("package_native_composition_source_mismatch")
    selected = validate_core_model_json_artifact(
        ProgramGraphActuationSelection, store, actual.actuation_selection_ref
    )
    if selected.selected_intervention_ids != arm.measures:
        raise ValueError("package_native_denominator_does_not_match_selected_measures")
    return composition, snapshot


def _completions(
    store: FileSystemCAS, basis: _Basis, ref: StateSnapshotRef
) -> tuple[int, frozenset[int]]:
    slot = basis.world.slot_binding(basis.metric.slot_id)
    threshold = basis.metric.threshold
    if slot is None or threshold is None:
        raise ValueError("package_completion_slot_unavailable")
    state = load_state_snapshot(store, snapshot_ref=ref)
    values = np.asarray(get_state_path(state, slot.state_path))
    if (
        values.ndim != 1
        or values.dtype.kind not in {"f", "i", "u"}
        or not np.isfinite(values).all()
    ):
        raise ValueError("package_completion_roster_has_no_finite_native_values")
    if not len(values):
        raise ValueError("package_completion_roster_empty")
    return len(values), frozenset(int(index) for index in np.flatnonzero(values >= threshold))


def _status(
    readings: tuple[PackageLegalReading, ...],
    checks: tuple[MeasuredBoundReading, ...],
    missing: dict[str, _Selection],
    resource: Literal["within_limit", "exceeded", "unavailable"],
    limitations: tuple[str, ...],
) -> _Status:
    if (
        missing
        or resource == "exceeded"
        or any(row.status == "violated" for row in checks)
        or any(row.status == "inapplicable" for row in readings)
    ):
        return "blocked"
    if any(row.status == "contested" for row in readings):
        return "contested"
    if (
        limitations
        or any(row.status != "admissible" for row in readings)
        or any(row.status != "compliant" for row in checks)
    ):
        return "limited"
    return "admissible"


def _arm_reading(
    store: FileSystemCAS,
    request: PolicyPackageRequest,
    basis: _Basis,
    arm: _NativeArm,
    baseline: tuple[int, frozenset[int]] | None,
) -> tuple[PackageArmReading, frozenset[int] | None]:
    actual = _observation(store, request, basis, arm)
    missing = _unclosed(basis.needs, arm.measures)
    obligations = tuple(row for row in basis.legal if row.measure_id in arm.measures)
    checks = ()
    completed = None
    nodes = ()
    limits = []
    if missing:
        limits.append("mandatory_execution_prerequisites_unselected")
    elif actual is None or baseline is None:
        limits.append("selected_native_recalculation_required")
    else:
        composition, snapshot = actual
        nodes = tuple(row.node_id for row in composition.participants)
        checks = _checks(
            basis.prepared,
            {
                item.metric_id: _measure(store, basis.world, snapshot, item)
                for item in basis.metrics
            },
        )
        size, reached = _completions(store, basis, snapshot)
        if size != baseline[0]:
            raise ValueError("package_completion_roster_changed")
        completed = reached.difference(baseline[1])
    if basis.prepared.decision.controlling_rule is None:
        limits.append("protected_measured_rule_not_established")
    if basis.capacity_limitation is not None:
        limits.append(basis.capacity_limitation)
    demand = len(completed) if completed is not None else None
    if demand is None or basis.capacity is None:
        resource = "unavailable"
    else:
        resource = "exceeded" if demand > basis.capacity else "within_limit"
    return PackageArmReading(
        measures=arm.measures,
        status=_status(obligations, checks, missing, resource, tuple(limits)),
        service_slots_used=demand,
        resource_state=resource,
        hard_bounds=checks,
        unresolved_prerequisites=missing,
        composition_ref=arm.composition_ref,
        active_plan_nodes=nodes,
        reasons=(
            *limits,
            *(
                f"{row.measure_id}:{row.reason}"
                for row in obligations
                if row.status != "admissible"
            ),
            *(f"{row.constraint_id}:{row.reason}" for row in checks if row.status != "compliant"),
            *(("shared_service_slot_capacity_exceeded",) if resource == "exceeded" else ()),
        ),
    ), completed


def _interaction(
    readings: dict[_Selection, PackageArmReading], measures: _Selection
) -> PackageInteraction:
    values = [
        (len(measures) - size, readings[part].service_slots_used)
        for size in range(len(measures) + 1)
        for part in combinations(measures, size)
    ]
    result = sum((-1) ** offset * value for offset, value in values if value is not None)
    return PackageInteraction(
        measures=measures,
        additional_service_slots=result if all(value is not None for _, value in values) else None,
    )


def execute_policy_package(
    store: FileSystemCAS, request: PolicyPackageRequest, *, trust: PolicyPackageTrust
) -> ArtifactRef:
    """Run actual native selections against the same selected baseline and persist their inputs."""
    request = PolicyPackageRequest.model_validate(request)
    trust = PolicyPackageTrust.model_validate(trust)
    basis = _basis(store, request, trust)
    arms = []
    for selected in sorted(
        _denominator(basis, request) | {_residual(basis, request)}, key=lambda row: (len(row), row)
    ):
        composition = None
        if not _unclosed(basis.needs, selected):
            selection = create_program_graph_actuation_selection(
                store,
                program_ref=basis.source.program_graph_ref,
                exec_plan_ref=basis.source.exec_plan_ref,
                selected_intervention_ids=selected,
            )
            native = ExecuteRequest.model_validate(
                {
                    **basis.source.request.model_dump(),
                    "schema_version": "1.1",
                    "actuation_selection_ref": selection,
                }
            )
            execution, composition = execute_composed_program(
                store, native, candidate_ref=request.candidate_id
            )
            if not execution.ok or composition is None:
                raise ValueError(
                    f"package_native_trial_did_not_establish_composition:{selected}:{execution.notes}"
                )
        arms.append(_NativeArm(measures=selected, composition_ref=composition))
    receipt = _Receipt(request=request, arms=tuple(arms))
    return store.put_json(
        receipt.model_dump(mode="json"),
        PutOptions(
            kind=receipt.ARTIFACT_KIND,
            media_type=receipt.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=receipt.ARTIFACT_SCHEMA_NAME, version=receipt.ARTIFACT_SCHEMA_VERSION
            ),
            producer=_PRODUCER,
            inputs=_inputs(receipt),
        ),
        return_selected_profile=True,
    )


def read_policy_package(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: PolicyPackageTrust
) -> PolicyPackageRead:
    """Reopen exact legal and native sources and recompute package, interactions, and residue."""
    if ref.manifest_profile_sha256 is None:
        raise ValueError("package_read_requires_exact_selected_result")
    trust = PolicyPackageTrust.model_validate(trust)
    receipt = validate_core_model_json_artifact(_Receipt, store, ref)
    manifest = store.get_manifest(ref)
    if manifest.producer != _PRODUCER or list(manifest.inputs) != _inputs(receipt):
        raise ValueError("package_selected_receipt_owner_or_inputs_mismatch")
    request = receipt.request
    basis = _basis(store, request, trust)
    arms = {row.measures: row for row in receipt.arms}
    fixed = _denominator(basis, request)
    if (
        tuple(arms) != tuple(sorted(arms, key=lambda row: (len(row), row)))
        or len(arms) != len(receipt.arms)
        or not fixed <= arms.keys()
        or len(arms.keys() - fixed) > 1
        or any(
            row != tuple(sorted(set(row))) or not set(row) <= set(basis.measure_ids) for row in arms
        )
    ):
        raise ValueError("package_native_receipt_inventory_mismatch")
    baseline_result = _observation(store, request, basis, arms[()])
    baseline = (
        _completions(store, basis, baseline_result[1]) if baseline_result is not None else None
    )
    readings = {}
    completions = {}
    selected_residual = _residual(basis, request)
    arms.setdefault(selected_residual, _NativeArm(measures=selected_residual, composition_ref=None))
    for key, arm in arms.items():
        readings[key], completions[key] = _arm_reading(store, request, basis, arm, baseline)
    full, residual = readings[basis.measure_ids], readings[selected_residual]
    full_completed, residual_completed = completions[full.measures], completions[residual.measures]
    pairs = tuple(_interaction(readings, pair) for pair in combinations(full.measures, 2))
    triple = _interaction(readings, full.measures) if len(full.measures) == 3 else None
    lost = tuple(
        item
        for item in (*pairs, *((triple,) if triple is not None else ()))
        if item.additional_service_slots and not set(item.measures) <= set(residual.measures)
    )
    lost_slots = gained_slots = None
    if full_completed is not None and residual_completed is not None:
        lost_slots = len(full_completed - residual_completed)
        gained_slots = len(residual_completed - full_completed)
    return PolicyPackageRead(
        result_ref=ref,
        request=request,
        case_id=basis.case_id,
        district=basis.world.region_or_jurisdiction,
        model_population_scope=basis.world.population_scope,
        model_valid_time_scope=basis.world.valid_time_scope,
        model_transaction_time=basis.world.tx_time_scope,
        policy_ref=basis.policy_ref,
        capacity_limit=basis.capacity,
        capacity_limitation=basis.capacity_limitation,
        legal=basis.legal,
        baseline=readings[()],
        singletons=tuple(readings[(name,)] for name in full.measures),
        pairs=tuple(readings[pair] for pair in combinations(full.measures, 2)),
        full=full,
        residual=residual,
        held_measures=tuple(sorted(set(full.measures) - set(residual.measures))),
        pairwise_interactions=pairs,
        triple_interaction=triple,
        lost_interactions=lost,
        lost_service_slots=lost_slots,
        gained_service_slots=gained_slots,
        recalculation_required=residual.composition_ref is None,
    )


def _verify_party_signature(
    store: FileSystemCAS, ref: ArtifactRef, *, signer: PackageMandateSigner
) -> None:
    verifier = Ed25519Verifier(strict_identity=True)
    fingerprint = verifier.load_trusted_key_pem(
        signer.public_key_pem.encode("ascii"), identity=signer.signer_identity
    )
    receipt = store.verify_signature(ref, verifier)
    if (
        not receipt.ok
        or receipt.key_id != fingerprint
        or receipt.signer_identity != signer.signer_identity
    ):
        raise ValueError("package_party_signature_unverified")


def _read_mandate_profile(store: FileSystemCAS, trust: PolicyPackageTrust) -> PackageMandateProfile:
    if (
        trust.mandate_profile_ref is None
        or trust.mandate_profile_identity is None
        or trust.mandate_profile_public_key_pem is None
    ):
        raise ValueError("package_mandate_profile_not_configured")
    ref = trust.mandate_profile_ref
    if ref.manifest_profile_sha256 is None:
        raise ValueError("package_mandate_profile_requires_exact_selected_ref")
    receipt = validate_core_model_json_artifact(_MandateProfileReceipt, store, ref)
    manifest = store.get_manifest(ref)
    if (
        ref.kind != receipt.ARTIFACT_KIND
        or manifest.artifact_schema != SchemaInfo(name=receipt.ARTIFACT_SCHEMA_NAME, version="1.0")
        or manifest.producer != _MANDATE_PROFILE_PRODUCER
        or manifest.inputs
    ):
        raise ValueError("package_mandate_profile_owner_schema_or_inputs_mismatch")
    verifier = Ed25519Verifier(strict_identity=True)
    fingerprint = verifier.load_trusted_key_pem(
        trust.mandate_profile_public_key_pem.encode("ascii"),
        identity=trust.mandate_profile_identity,
    )
    signature = store.verify_signature(ref, verifier)
    if (
        not signature.ok
        or signature.key_id != fingerprint
        or signature.signer_identity != trust.mandate_profile_identity
    ):
        raise ValueError("package_mandate_profile_signature_unverified")
    appointment_fingerprints = []
    for appointment in receipt.profile.appointments:
        party_verifier = Ed25519Verifier(strict_identity=True)
        appointment_fingerprints.append(
            party_verifier.load_trusted_key_pem(
                appointment.public_key_pem.encode("ascii"),
                identity=appointment.signer_identity,
            )
        )
    if len(set(appointment_fingerprints)) != len(appointment_fingerprints) or (
        fingerprint in appointment_fingerprints
    ):
        raise ValueError("package_mandate_parties_not_independently_keyed")
    if (trust.holder_exchange is not None) != any(
        row.holder_capacity is not None for row in receipt.profile.appointments
    ):
        raise ValueError("package_mandate_holder_exchange_configuration_mismatch")
    return receipt.profile


def _trusted_party(profile: PackageMandateProfile, party_id: str) -> PackageMandateSigner:
    selected = [row for row in profile.appointments if row.party_id == party_id]
    if len(selected) != 1:
        raise ValueError("package_party_signer_not_configured")
    return selected[0]


def _read_mandate(
    store: FileSystemCAS,
    ref: ArtifactRef,
    *,
    profile: PackageMandateProfile,
    source_package_ref: ArtifactRef,
    policy_ref: ArtifactRef,
    request: PolicyPackageRequest,
    prior: dict[tuple[str, str, str, str | None], PolicyPackageMandate],
) -> PolicyPackageMandate:
    if ref.manifest_profile_sha256 is None:
        raise ValueError("package_mandate_requires_exact_selected_ref")
    value = validate_core_model_json_artifact(PolicyPackageMandate, store, ref)
    manifest = store.get_manifest(ref)
    if (
        ref.kind != _MANDATE_KIND
        or manifest.artifact_schema
        != SchemaInfo(name="polisyos.runtime.PolicyPackageMandate", version="1.0")
        or manifest.producer != _MANDATE_PRODUCER
        or list(manifest.inputs) != _mandate_inputs(value)
    ):
        raise ValueError("package_mandate_owner_schema_or_inputs_mismatch")
    signer = _trusted_party(profile, value.party_id)
    _verify_party_signature(store, ref, signer=signer)
    if not _exact(value.package_ref, source_package_ref) or not _exact(
        value.policy_ref, policy_ref
    ):
        raise ValueError("package_mandate_exact_edition_mismatch")
    all_measures = set(request.legal_refs)
    if value.record_type == "grant":
        if signer.holder_capacity is None and value.holder_capacity_ref is not None:
            raise ValueError("package_mandate_holder_capacity_not_appointed")
        if value.scope != signer.scope or value.scope != request.legal_scope:
            raise ValueError("package_mandate_scope_exceeds_independent_appointment")
        if (
            value.valid_from is None
            or value.valid_until is None
            or value.valid_from < signer.valid_from
            or value.valid_until > signer.valid_until
            or value.valid_from < value.issued_at.date()
            or value.max_service_slots is None
            or value.max_service_slots > signer.max_service_slots
            or not set(value.measures) <= set(signer.measures)
            or not set(signer.required_order) <= set(value.required_order)
        ):
            raise ValueError("package_mandate_grant_exceeds_independent_appointment")
        if not set(value.measures) <= all_measures:
            raise ValueError("package_mandate_unknown_measure")
        required_basis = {
            artifact_ref_identity_key(request.legal_refs[measure]) for measure in value.measures
        }
        if not required_basis <= {artifact_ref_identity_key(ref) for ref in value.basis_refs}:
            raise ValueError("package_mandate_measure_basis_mismatch")
        if any(
            before not in all_measures or after not in all_measures
            for before, after in value.required_order
        ):
            raise ValueError("package_mandate_order_references_unknown_measure")
        allowed_basis = {
            artifact_ref_identity_key(request.legal_refs[measure]) for measure in value.measures
        }
        allowed_basis.add(artifact_ref_identity_key(request.capacity_ref))
        if any(artifact_ref_identity_key(ref) not in allowed_basis for ref in value.basis_refs):
            raise ValueError("package_mandate_basis_ref_outside_scoped_inputs")
    else:
        if value.withdraws_ref is None:
            raise ValueError("package_mandate_withdrawal_target_mismatch")
        prior_value = prior.get(artifact_ref_identity_key(value.withdraws_ref))
        if (
            prior_value is None
            or prior_value.record_type != "grant"
            or prior_value.party_id != value.party_id
            or not _exact(prior_value.package_ref, value.package_ref)
            or not _exact(prior_value.policy_ref, value.policy_ref)
            or prior_value.scope != value.scope
            or prior_value.valid_from is None
            or value.effective_from < prior_value.valid_from
            or value.issued_at < prior_value.issued_at
        ):
            raise ValueError("package_mandate_withdrawal_target_mismatch")
        if (
            value.scope != signer.scope
            or value.issued_at.date() < signer.valid_from
            or value.effective_from < signer.valid_from
            or value.effective_from >= signer.valid_until
        ):
            raise ValueError("package_mandate_withdrawal_exceeds_independent_appointment")
    return value


def _read_mandated_receipt(store: FileSystemCAS, ref: ArtifactRef) -> _MandatedReceipt:
    if ref.manifest_profile_sha256 is None:
        raise ValueError("mandated_package_read_requires_exact_selected_result")
    receipt = validate_core_model_json_artifact(_MandatedReceipt, store, ref)
    manifest = store.get_manifest(ref)
    if (
        ref.kind != receipt.ARTIFACT_KIND
        or manifest.artifact_schema
        != SchemaInfo(name=receipt.ARTIFACT_SCHEMA_NAME, version=receipt.ARTIFACT_SCHEMA_VERSION)
        or manifest.producer != _PRODUCER
        or list(manifest.inputs) != _mandated_inputs(receipt)
        or receipt.source_package_ref.kind != _Receipt.ARTIFACT_KIND
    ):
        raise ValueError("mandated_package_owner_or_inputs_mismatch")
    return receipt


def _current_party_mandates(
    mandates: list[tuple[ArtifactRef, PolicyPackageMandate]],
    today: date,
    package_scope: LegalActionScope,
) -> list[tuple[ArtifactRef, PolicyPackageMandate]]:
    withdrawn = {
        artifact_ref_identity_key(value.withdraws_ref)
        for _, value in mandates
        if value.withdraws_ref is not None and value.effective_from <= today
    }
    return [
        (ref, value)
        for ref, value in mandates
        if value.record_type == "grant"
        and value.valid_from is not None
        and value.valid_until is not None
        and value.valid_from <= today < value.valid_until
        and value.scope == package_scope
        and artifact_ref_identity_key(ref) not in withdrawn
    ]


def _bind_holder_capacity(
    store: FileSystemCAS,
    package_ref: ArtifactRef,
    profile: PackageMandateProfile,
    trust: PackageHolderExchangeTrust,
    active: list[tuple[ArtifactRef, PolicyPackageMandate]],
) -> tuple[list[tuple[ArtifactRef, PolicyPackageMandate]], tuple[str, ...]]:
    holders = {
        row.party_id: row.holder_capacity
        for row in profile.appointments
        if row.holder_capacity is not None
    }
    reader = PackageHolderCapacityReader(store, trust, holders.values())
    eligible = []
    exclusions = []
    for ref, mandate in active:
        selection = mandate.holder_capacity_ref
        if selection is None or mandate.max_service_slots is None:
            exclusions.append(f"{mandate.party_id}:holder_capacity_input_missing")
            continue
        try:
            available = reader.read(holders[mandate.party_id], package_ref, selection)
        except SourceAccessRefusal as exc:
            exclusions.append(f"{mandate.party_id}:{exc.reason}")
        except (ArtifactOwnershipError, FileNotFoundError):
            exclusions.append(f"{mandate.party_id}:holder_capacity_artifact_unavailable")
        else:
            ceiling = min(mandate.max_service_slots, available)
            eligible.append((ref, mandate.model_copy(update={"max_service_slots": ceiling})))
    return eligible, tuple(exclusions)


def _party_mandate_readings(
    mandates: list[tuple[ArtifactRef, PolicyPackageMandate]],
    active_mandates: list[tuple[ArtifactRef, PolicyPackageMandate]],
    evaluated_at: datetime,
) -> tuple[PackageMandatePartyReading, ...]:
    by_party: dict[str, list[tuple[ArtifactRef, PolicyPackageMandate]]] = {}
    for row in mandates:
        by_party.setdefault(row[1].party_id, []).append(row)
    active_by_party: dict[str, list[PolicyPackageMandate]] = {}
    for _, value in active_mandates:
        active_by_party.setdefault(value.party_id, []).append(value)
    readings = []
    for party_id, records in sorted(by_party.items()):
        grants = [(ref, value) for ref, value in records if value.record_type == "grant"]
        withdrawals = [(ref, value) for ref, value in records if value.record_type == "withdrawal"]
        withdrawn = {
            artifact_ref_identity_key(value.withdraws_ref)
            for _, value in withdrawals
            if value.withdraws_ref is not None and value.effective_from <= evaluated_at.date()
        }
        active = active_by_party.get(party_id, [])
        if active:
            status = "active"
        elif any(artifact_ref_identity_key(ref) in withdrawn for ref, _ in grants):
            status = "withdrawn"
        elif any(
            value.valid_from is not None
            and value.valid_until is not None
            and value.valid_from <= evaluated_at.date() < value.valid_until
            for _, value in grants
        ):
            status = "out_of_scope"
        elif grants:
            status = "expired"
        else:
            status = "out_of_scope"
        basis_by_identity: dict[tuple[str, str, str, str | None], ArtifactRef] = {}
        for value in active:
            for ref in value.basis_refs:
                basis_by_identity.setdefault(artifact_ref_identity_key(ref), ref)
        readings.append(
            PackageMandatePartyReading(
                party_id=party_id,
                status=status,
                grant_refs=tuple(ref for ref, _ in grants),
                withdrawal_refs=tuple(ref for ref, _ in withdrawals),
                measures=tuple(sorted({measure for value in active for measure in value.measures})),
                max_service_slots=(
                    min(value.max_service_slots for value in active) if active else None
                ),
                basis_refs=tuple(basis_by_identity.values()),
            )
        )
    return tuple(readings)


def _mandate_review(
    package: PolicyPackageRead,
    mandates: list[tuple[ArtifactRef, PolicyPackageMandate]],
    active: list[tuple[ArtifactRef, PolicyPackageMandate]],
    *,
    result_ref: ArtifactRef,
    evaluated_at: datetime,
    holder_exclusions: tuple[str, ...] = (),
) -> PackageMandateReview:
    parties = _party_mandate_readings(mandates, active, evaluated_at)
    party_ids = {value.party_id for _, value in active}
    scopes = {value.scope for _, value in active}
    common_scope = next(iter(scopes)) if len(scopes) == 1 and len(party_ids) >= 2 else None
    from_dates = [value.valid_from for _, value in active if value.valid_from is not None]
    until_dates = [value.valid_until for _, value in active if value.valid_until is not None]
    common_from = max(from_dates) if from_dates else None
    common_until = min(until_dates) if until_dates else None
    if common_from is not None and common_until is not None and common_from >= common_until:
        common_scope = None

    active_by_party: dict[str, list[PolicyPackageMandate]] = {}
    for _, value in active:
        active_by_party.setdefault(value.party_id, []).append(value)
    owners_by_measure: dict[str, set[str]] = {}
    for party_id, rows in active_by_party.items():
        for measure in {measure for row in rows for measure in row.measures}:
            owners_by_measure.setdefault(measure, set()).add(party_id)
    arms = {
        tuple(sorted(row.measures)): row
        for row in (
            package.baseline,
            *package.singletons,
            *package.pairs,
            package.full,
            package.residual,
        )
    }
    candidates = []
    separate = set()
    for arm in arms.values():
        selected = set(arm.measures)
        if not selected or not selected <= owners_by_measure.keys():
            continue
        owners = set().union(*(owners_by_measure[measure] for measure in selected))
        if not owners:
            continue
        selected_order = tuple(arm.active_plan_nodes)
        position = {measure: index for index, measure in enumerate(selected_order)}
        order_ok = True
        for _, value in active:
            for before, after in value.required_order:
                if after in selected and (
                    before not in selected or position.get(before, -1) >= position.get(after, -1)
                ):
                    order_ok = False
        resource_ok = True
        marginal_by_party = dict.fromkeys(owners, 0)
        prefix: list[str] = []
        previous_total = 0
        for measure in selected_order:
            prefix.append(measure)
            prefix_arm = arms.get(tuple(sorted(prefix)))
            if prefix_arm is None or prefix_arm.service_slots_used is None:
                resource_ok = False
                continue
            current_total = prefix_arm.service_slots_used
            if current_total < previous_total:
                resource_ok = False
                continue
            marginal = current_total - previous_total
            previous_total = current_total
            for party_id in owners_by_measure.get(measure, ()):
                if party_id in marginal_by_party:
                    marginal_by_party[party_id] += marginal
        for party_id in owners:
            party_rows = active_by_party[party_id]
            caps = [row.max_service_slots for row in party_rows]
            if not caps or any(cap is None for cap in caps):
                resource_ok = False
                continue
            if marginal_by_party[party_id] > min(cap for cap in caps if cap is not None):
                resource_ok = False
        feasible = (
            arm.status == "admissible"
            and arm.resource_state == "within_limit"
            and not arm.unresolved_prerequisites
            and order_ok
            and resource_ok
        )
        if feasible and len(owners) == 1:
            separate.add(selected_order)
        if feasible and len(owners) >= 2 and common_scope is not None:
            candidates.append(arm)
    candidates.sort(key=lambda row: (-len(row.measures), row.service_slots_used or 0, row.measures))
    joint = candidates[0] if candidates else None
    if joint is not None:
        joint_stage = tuple(joint.active_plan_nodes)
        joint_status = "admissible"
        joint_slots = joint.service_slots_used
        reasons = ()
    else:
        joint_stage = ()
        joint_status = "limited" if separate else "blocked"
        joint_slots = None
        reasons = (
            "two_active_party_mandates_not_established"
            if len(party_ids) < 2
            else "party_scope_or_validity_intersection_not_established"
            if common_scope is None
            else "no_joint_native_arm_within_order_and_resource_limits",
        )
    return PackageMandateReview(
        package_ref=result_ref,
        policy_ref=package.policy_ref,
        evaluated_at=evaluated_at,
        common_scope=common_scope,
        common_window_from=common_from if common_scope is not None else None,
        common_window_until=common_until if common_scope is not None else None,
        joint_stage=joint_stage,
        joint_status=joint_status,
        joint_service_slots=joint_slots,
        separately_executable=tuple(sorted(separate)),
        parties=parties,
        reasons=(*reasons, *holder_exclusions),
    )


def read_mandated_policy_package(
    store: FileSystemCAS, ref: ArtifactRef, *, trust: PolicyPackageTrust
) -> PolicyPackageMandatedRead:
    """Reopen the exact package, party signatures and the resulting joint stage."""
    trust = PolicyPackageTrust.model_validate(trust)
    profile = _read_mandate_profile(store, trust)
    receipt = _read_mandated_receipt(store, ref)
    if trust.mandate_profile_ref is None or not _exact(
        receipt.mandate_profile_ref, trust.mandate_profile_ref
    ):
        raise ValueError("mandated_package_appointment_profile_mismatch")
    successor = receipt
    predecessor_ref = receipt.predecessor_ref
    seen = {artifact_ref_identity_key(ref)}
    while predecessor_ref is not None:
        predecessor_key = artifact_ref_identity_key(predecessor_ref)
        if predecessor_key in seen:
            raise ValueError("mandated_package_history_cycle")
        seen.add(predecessor_key)
        previous = _read_mandated_receipt(store, predecessor_ref)
        if (
            not _exact(previous.source_package_ref, receipt.source_package_ref)
            or not _exact(previous.mandate_profile_ref, receipt.mandate_profile_ref)
            or len(successor.mandate_refs) <= len(previous.mandate_refs)
            or successor.mandate_refs[: len(previous.mandate_refs)] != previous.mandate_refs
            or successor.evaluated_at < previous.evaluated_at
        ):
            raise ValueError("mandated_package_history_not_append_only")
        successor = previous
        predecessor_ref = previous.predecessor_ref
    package = read_policy_package(store, receipt.source_package_ref, trust=trust)
    loaded: dict[tuple[str, str, str, str | None], PolicyPackageMandate] = {}
    mandates = []
    for mandate_ref in receipt.mandate_refs:
        mandate = _read_mandate(
            store,
            mandate_ref,
            profile=profile,
            source_package_ref=receipt.source_package_ref,
            policy_ref=package.policy_ref,
            request=package.request,
            prior=loaded,
        )
        loaded[artifact_ref_identity_key(mandate_ref)] = mandate
        mandates.append((mandate_ref, mandate))
    active = _current_party_mandates(
        mandates, receipt.evaluated_at.date(), package.request.legal_scope
    )
    holder_exclusions = ()
    if trust.holder_exchange is not None and active:
        active, holder_exclusions = _bind_holder_capacity(
            store, receipt.source_package_ref, profile, trust.holder_exchange, active
        )
    review = _mandate_review(
        package,
        mandates,
        active,
        result_ref=ref,
        evaluated_at=receipt.evaluated_at,
        holder_exclusions=holder_exclusions,
    )
    return PolicyPackageMandatedRead(
        result_ref=ref,
        source_package_ref=receipt.source_package_ref,
        mandate_profile_ref=receipt.mandate_profile_ref,
        predecessor_ref=receipt.predecessor_ref,
        mandate_refs=receipt.mandate_refs,
        package=package,
        mandate_review=review,
    )


def read_policy_package_party_view(
    store: FileSystemCAS,
    package_ref: ArtifactRef,
    reader_request_ref: ArtifactRef,
    *,
    trust: PolicyPackageTrust,
    now: AwareDatetime | None = None,
) -> PolicyPackagePartyView:
    """Return only one configured party's signed basis after a fresh signed request."""
    trust = PolicyPackageTrust.model_validate(trust)
    if reader_request_ref.manifest_profile_sha256 is None:
        raise ValueError("package_reader_request_requires_exact_selected_ref")
    receipt = validate_core_model_json_artifact(_ReaderRequestReceipt, store, reader_request_ref)
    manifest = store.get_manifest(reader_request_ref)
    if (
        reader_request_ref.kind != receipt.ARTIFACT_KIND
        or manifest.artifact_schema
        != SchemaInfo(name=receipt.ARTIFACT_SCHEMA_NAME, version=receipt.ARTIFACT_SCHEMA_VERSION)
        or manifest.producer != _READER_PRODUCER
        or list(manifest.inputs)
        != [input_ref_from_artifact_ref(receipt.request.package_ref, role="requested_package")]
        or not _exact(receipt.request.package_ref, package_ref)
    ):
        raise ValueError("package_reader_request_edition_or_inputs_mismatch")
    profile = _read_mandate_profile(store, trust)
    signer = _trusted_party(profile, receipt.request.party_id)
    _verify_party_signature(store, reader_request_ref, signer=signer)
    current_at = now or datetime.now(UTC)
    if receipt.request.requested_at > current_at:
        raise ValueError("package_reader_request_not_yet_valid")
    if receipt.request.expires_at <= current_at:
        raise ValueError("package_reader_request_expired")
    if not signer.valid_from <= current_at.date() < signer.valid_until:
        raise ValueError("package_reader_request_outside_appointment_window")
    package = read_mandated_policy_package(store, package_ref, trust=trust)
    party = next(
        (row for row in package.mandate_review.parties if row.party_id == receipt.request.party_id),
        None,
    )
    if party is None:
        raise ValueError("package_reader_party_has_no_selected_mandate")
    if receipt.request.requested_at < package.mandate_review.evaluated_at:
        raise ValueError("package_reader_request_precedes_mandate_evaluation")
    if package.mandate_review.evaluated_at > current_at:
        raise ValueError("package_reader_current_time_precedes_mandate_evaluation")
    grant_records = []
    withdrawal_records = []
    for mandate_ref in (*party.grant_refs, *party.withdrawal_refs):
        mandate = validate_core_model_json_artifact(PolicyPackageMandate, store, mandate_ref)
        if mandate.record_type == "grant":
            grant_records.append((mandate_ref, mandate))
        else:
            withdrawal_records.append(mandate)
    current_grants = [
        (mandate_ref, mandate)
        for mandate_ref, mandate in grant_records
        if mandate.valid_from is not None
        and mandate.valid_until is not None
        and mandate.valid_from <= current_at.date() < mandate.valid_until
        and not any(
            withdrawal.withdraws_ref is not None
            and _exact(withdrawal.withdraws_ref, mandate_ref)
            and withdrawal.effective_from <= current_at.date()
            for withdrawal in withdrawal_records
        )
    ]
    if not current_grants or party.status != "active":
        raise ValueError("package_reader_party_mandate_not_current")
    return PolicyPackagePartyView(
        result_ref=package_ref,
        source_package_ref=package.source_package_ref,
        mandate_profile_ref=package.mandate_profile_ref,
        policy_ref=package.package.policy_ref,
        reader_request_ref=reader_request_ref,
        evaluated_at=package.mandate_review.evaluated_at,
        party_id=party.party_id,
        party_status=party.status,
        joint_stage=package.mandate_review.joint_stage,
        joint_status=package.mandate_review.joint_status,
        joint_service_slots=package.mandate_review.joint_service_slots,
        measures=party.measures,
        mandate_refs=(*party.grant_refs, *party.withdrawal_refs),
        basis_refs=party.basis_refs,
    )
