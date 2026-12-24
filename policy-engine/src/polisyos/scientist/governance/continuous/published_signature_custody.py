"""Persist and revisit advisory custody evidence for public signatures.

This module watches only an explicitly supplied population.  Its production
default is an unappointed provider, so the absence of a population is a
persisted ``not_established`` nonreceipt rather than an all-clear.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core import artifacts as core_artifacts
from polisyos.core import canon as core_canon
from polisyos.scientist.governance.continuous.governed_public_record_contracts import (
    GovernedPublicRecordBoundaryRead,
)
from polisyos.scientist.governance.continuous.monitors import (
    GovernanceMonitorEvent,
    monitor_event_id,
    persist_governance_monitor_event,
)

if TYPE_CHECKING:
    from polisyos.scientist.governance.continuous.governed_public_record import (
        GovernedPublicRecordOwner,
        GovernedPublicRecordProjection,
    )

PUBLIC_SIGNATURE_POPULATION_KIND = "scientist.public_signature_population"
PUBLIC_SIGNATURE_POPULATION_SCHEMA_NAME = "polisyos.scientist.PublicSignaturePopulation"
PUBLIC_SIGNATURE_CUSTODY_SCAN_KIND = "scientist.published_signature_custody_scan"
PUBLIC_SIGNATURE_CUSTODY_SCAN_SCHEMA_NAME = "polisyos.scientist.PublishedSignatureCustodyScan"
_SCHEMA_VERSION = "1.0"
_CANON = core_canon.CanonSpec(forbid_floats=False)


class PublicSignaturePopulationMember(BaseModel):
    """One public signature whose freshness must remain under custody."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    signature_ref: core_artifacts.ArtifactRef
    decision_packet_ref: core_artifacts.ArtifactRef
    affected_claim_ids: tuple[str, ...] = Field(min_length=1)
    published_at: datetime
    staleness_after_seconds: int = Field(gt=0)


class PublicSignaturePopulationSnapshot(BaseModel):
    """A resolved, non-vacuous population supplied by an appointed producer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    population_id: str = Field(min_length=1)
    population_provenance: Literal["institutionally_supplied", "synthetic_test"]
    members: tuple[PublicSignaturePopulationMember, ...] = Field(min_length=1)
    captured_at: datetime


class PublicRecordInventoryRead(BaseModel):
    """Actual controlled inventory read, without a global-publication inference."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    boundary: Literal["report_source", "admission_owner"]
    outcome: Literal["read", "read_failed"]
    # The canonical JSON decoder supplies arrays; only their container becomes
    # an immutable tuple. Strict element types and forbidden extras are retained.
    record_ids: tuple[str, ...] = Field(default=(), strict=False)
    input_reads: tuple[GovernedPublicRecordBoundaryRead, ...] = Field(default=(), strict=False)
    unresolved_by_construction: tuple[str, ...] = Field(
        default=("unselected_report_index_extensions", "uncontrolled_public_signature_history"),
        strict=False,
    )


class PersistedPublicSignaturePopulation(BaseModel):
    """Persisted population handle with runtime-only owner selectors.

    No unverified snapshot crosses the watcher boundary. Selectors are not authority;
    every protected open re-resolves the current owner closure.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    population_ref: core_artifacts.ArtifactRef
    population_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    snapshot: PublicSignaturePopulationSnapshot
    record_inspections: tuple[PublicRecordPopulationInspection, ...] = ()
    inventory_reads: tuple[PublicRecordInventoryRead, ...] = ()
    # Runtime correlation only; absent from the persisted snapshot and never authority.
    governed_record_ids: tuple[str, ...] = ()
    input_scope: str = "supplied_population_snapshot_and_member_artifacts"
    unresolved_by_construction: tuple[str, ...] = ("uncontrolled_public_signature_history",)


class PublicRecordPopulationInspection(BaseModel):
    """Diagnostic report observation, never evidence of a governed policy signature."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    record_id: str = Field(min_length=1, max_length=128)
    report_authentication: Literal["verified", "invalid", "not_established"]
    reason: Literal[
        "promoted_record_missing",
        "record_not_authenticated",
        "record_binding_mismatch",
        "promoted_record_not_admitted",
        "record_verification_error",
        "promoted_record_admitted",
    ]


class PublicSignaturePopulationNonReceipt(BaseModel):
    """Fail-closed population result for an unappointed or unresolved provider."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["not_established"] = "not_established"
    predicate_provenance: Literal["not_established"] = "not_established"
    reason: str = Field(min_length=1)
    record_inspections: tuple[PublicRecordPopulationInspection, ...] = ()
    inventory_reads: tuple[PublicRecordInventoryRead, ...] = ()
    input_scope: str = "unappointed_population_provider"
    unresolved_by_construction: tuple[str, ...] = ("uncontrolled_public_signature_history",)


class PublicVerificationRecordObservation(Protocol):
    """Read only the report result needed to refuse unsupported population admission."""

    @property
    def record_id(self) -> str:
        """Return the exact ID whose report was verified."""

    @property
    def report_authentication(self) -> Literal["verified", "invalid", "not_established"]:
        """Return authentication of the verifier report, not publication authority."""

    @property
    def promoted_record(self) -> GovernedPublicRecordProjection | None:
        """Return a candidate for independent admission, never authority by non-nullness."""


class PublicVerificationRecordSource(Protocol):
    """Inspect the report owner's local issued inventory without an HTTP dependency."""

    def issued_record_ids(self) -> tuple[str, ...]:
        """Return the controlled local report inventory or raise on unresolved storage."""

    def verify(self, record_id: str) -> PublicVerificationRecordObservation:
        """Reverify one persisted report; no report result grants policy authority."""


class PublicVerificationRecordPopulationProvider:
    """Inspect the controlled inventory and re-resolve every governed member's admission."""

    def __init__(
        self,
        *,
        source: PublicVerificationRecordSource,
        admission_source: GovernedPublicRecordOwner | None = None,
        store: core_artifacts.ArtifactStore | None = None,
    ) -> None:
        """Compose the actual admission owner separately from untrusted report observations."""
        self._source = source
        self._admission_source = admission_source
        self._store = store

    def resolve(
        self,
    ) -> PersistedPublicSignaturePopulation | PublicSignaturePopulationNonReceipt:
        """Persist admitted members or the actual read observations and unread boundaries."""

        inventory_reads: list[PublicRecordInventoryRead] = []
        governed_owner = None
        admitted_ids: tuple[str, ...] | None = None
        if self._admission_source is not None:
            from polisyos.scientist.governance.continuous.governed_public_record import (
                GovernedPublicRecordOwner,
            )

            owner = self._admission_source
            if type(owner) is not GovernedPublicRecordOwner or owner.store is not self._store:
                return PublicSignaturePopulationNonReceipt(
                    reason="governed_public_inventory_unresolvable",
                    inventory_reads=(
                        PublicRecordInventoryRead(
                            boundary="admission_owner", outcome="read_failed"
                        ),
                    ),
                    input_scope="supplied_reports_and_controlled_governed_inventory",
                    unresolved_by_construction=(
                        "unreadable_controlled_governed_inventory",
                        "uncontrolled_public_signature_history",
                    ),
                )
            governed_owner = owner
            try:
                admitted_ids = owner.reconcile_public_read_closures()
                inventory_reads.append(
                    PublicRecordInventoryRead(
                        boundary="admission_owner",
                        outcome="read",
                        record_ids=admitted_ids,
                        input_reads=owner.last_boundary_reads,
                        unresolved_by_construction=(
                            "unselected_index_extensions",
                            "other_owner_stores",
                            "unregistered_external_publications",
                        ),
                    )
                )
            except (KeyError, OSError, RuntimeError, TypeError, ValueError):
                inventory_reads.append(
                    PublicRecordInventoryRead(
                        boundary="admission_owner",
                        outcome="read_failed",
                        input_reads=owner.last_boundary_reads,
                        unresolved_by_construction=(
                            "unreadable_controlled_governed_inventory",
                            "deployment_root_custody_or_tenant_appointment_not_established",
                        ),
                    )
                )
                return PublicSignaturePopulationNonReceipt(
                    reason="governed_public_inventory_unresolvable",
                    inventory_reads=tuple(inventory_reads),
                    input_scope="supplied_reports_and_controlled_governed_inventory",
                    unresolved_by_construction=(
                        "unreadable_controlled_governed_inventory",
                        "uncontrolled_public_signature_history",
                    ),
                )

        try:
            record_ids = self._source.issued_record_ids()
            if (
                not isinstance(record_ids, tuple)
                or any(
                    not isinstance(record_id, str) or not 0 < len(record_id) <= 128
                    for record_id in record_ids
                )
                or len(set(record_ids)) != len(record_ids)
            ):
                raise ValueError("invalid local public report inventory")
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            return PublicSignaturePopulationNonReceipt(
                reason="public_record_inventory_unresolvable",
                inventory_reads=(
                    *inventory_reads,
                    PublicRecordInventoryRead(boundary="report_source", outcome="read_failed"),
                ),
                input_scope=(
                    "controlled_governed_inventory_and_failed_report_index"
                    if inventory_reads
                    else "controlled_issued_index_read_failed"
                ),
                unresolved_by_construction=(
                    "unreadable_controlled_issued_index",
                    "uncontrolled_public_signature_history",
                ),
            )

        inventory_reads.append(
            PublicRecordInventoryRead(
                boundary="report_source", outcome="read", record_ids=record_ids
            )
        )
        if governed_owner is not None and set(admitted_ids or ()) != {
            item for item in record_ids if item.startswith("gpr_")
        }:
            return PublicSignaturePopulationNonReceipt(
                reason="governed_public_inventory_not_reconciled",
                inventory_reads=tuple(inventory_reads),
                input_scope="supplied_reports_and_controlled_governed_inventory",
                unresolved_by_construction=(
                    "controlled_governed_inventory_disagreement",
                    "uncontrolled_public_signature_history",
                ),
            )
        inspections: list[PublicRecordPopulationInspection] = []
        members: list[PublicSignaturePopulationMember] = []
        governed_record_ids: list[str] = []
        governed_failure = False
        for record_id in sorted(record_ids):
            authentication: Literal["verified", "invalid", "not_established"] = "not_established"
            reason: Literal[
                "promoted_record_missing",
                "record_not_authenticated",
                "record_binding_mismatch",
                "promoted_record_not_admitted",
                "record_verification_error",
                "promoted_record_admitted",
            ] = "record_verification_error"
            try:
                report = self._source.verify(record_id)
                authentication = report.report_authentication
                if authentication not in ("verified", "invalid", "not_established"):
                    raise ValueError("unknown report authentication")
                if report.record_id != record_id:
                    reason = "record_binding_mismatch"
                elif authentication != "verified":
                    reason = "record_not_authenticated"
                elif report.promoted_record is not None:
                    reason = "promoted_record_not_admitted"
                    from polisyos.scientist.governance.continuous.governed_public_record import (
                        GovernedPublicRecordOwner,
                    )

                    owner = self._admission_source
                    if type(owner) is GovernedPublicRecordOwner and owner.store is self._store:
                        binding = owner.resolve_custody_binding(record_id)
                        if binding.record_id != record_id:
                            raise ValueError("governed custody record identity mismatch")
                        members.append(
                            PublicSignaturePopulationMember(
                                signature_ref=binding.signature_ref,
                                decision_packet_ref=binding.decision_packet_ref,
                                affected_claim_ids=binding.affected_claim_ids,
                                published_at=binding.published_at,
                                staleness_after_seconds=binding.staleness_after_seconds,
                            )
                        )
                        governed_record_ids.append(record_id)
                        reason = "promoted_record_admitted"
                else:
                    reason = "promoted_record_missing"
            except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
                authentication = "not_established"
                reason = "record_verification_error"
            if record_id.startswith("gpr_") and reason != "promoted_record_admitted":
                governed_failure = True
            inspections.append(
                PublicRecordPopulationInspection(
                    record_id=record_id, report_authentication=authentication, reason=reason
                )
            )

        if members and not governed_failure and self._store is not None:
            persisted = persist_public_signature_population(
                self._store,
                population_id="controlled_governed_public_records",
                population_provenance="institutionally_supplied",
                members=tuple(members),
                captured_at=datetime.now(UTC),
                governed_owner=governed_owner,
                governed_record_ids=tuple(governed_record_ids),
            )
            return persisted.model_copy(
                update={
                    "record_inspections": tuple(inspections),
                    "inventory_reads": tuple(inventory_reads),
                    "governed_record_ids": tuple(governed_record_ids),
                    "input_scope": "controlled_issued_index_and_listed_record_verification",
                }
            )
        return PublicSignaturePopulationNonReceipt(
            reason=(
                "public_record_verification_not_established"
                if any(row.reason != "promoted_record_missing" for row in inspections)
                else "governed_public_record_producer_missing"
            ),
            record_inspections=tuple(inspections),
            inventory_reads=tuple(inventory_reads),
            input_scope="controlled_issued_index_and_listed_record_verification",
            unresolved_by_construction=("uncontrolled_public_signature_history",),
        )


class PublicSignaturePopulationProvider(Protocol):
    """Resolve the whole signed population or a typed nonreceipt."""

    def resolve(
        self,
    ) -> PersistedPublicSignaturePopulation | PublicSignaturePopulationNonReceipt:
        """Return one exact population result without inventing an appointment."""


class UnappointedPublicSignaturePopulationProvider:
    """Production default: no public-signature population authority is appointed."""

    def resolve(self) -> PublicSignaturePopulationNonReceipt:
        """Return the explicit nonreceipt instead of treating absence as an empty set."""

        return PublicSignaturePopulationNonReceipt(
            reason="public_signature_population_provider_unappointed"
        )


class StaticPublicSignaturePopulationProvider:
    """Return one already-persisted population; intended for integration embeddings and tests."""

    def __init__(self, population: PersistedPublicSignaturePopulation) -> None:
        self._population = population

    def resolve(self) -> PersistedPublicSignaturePopulation:
        """Return the exact persisted population supplied at construction."""

        return self._population


class PublishedSignatureCustodyScan(BaseModel):
    """Persisted watcher outcome that never projects population absence as a pass."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    status: Literal["watched", "not_established", "blocked"]
    scanned_at: datetime
    predicate_provenance: Literal["institutionally_supplied", "synthetic_test", "not_established"]
    population_ref: core_artifacts.ArtifactRef | None = None
    population_content_hash: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    population_provenance: Literal["institutionally_supplied", "synthetic_test"] | None = None
    member_count: int = Field(ge=0)
    monitor_event_refs: tuple[core_artifacts.ArtifactRef, ...] = ()
    lifecycle_bridge_result_refs: tuple[core_artifacts.ArtifactRef, ...] = ()
    record_inspections: tuple[PublicRecordPopulationInspection, ...] = ()
    inventory_reads: tuple[PublicRecordInventoryRead, ...] = ()
    input_scope: str = "supplied_population_snapshot_and_member_artifacts"
    unresolved_by_construction: tuple[str, ...] = ("uncontrolled_public_signature_history",)
    reason: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_nonreceipt_boundary(self) -> PublishedSignatureCustodyScan:
        unresolved = self.population_ref is None and self.population_content_hash is None
        if unresolved:
            if (
                self.status == "watched"
                or self.predicate_provenance != "not_established"
                or self.population_provenance is not None
                or self.member_count != 0
                or self.monitor_event_refs
                or self.lifecycle_bridge_result_refs
            ):
                raise ValueError(
                    "unresolved population cannot carry a watched denominator or effect"
                )
            return self
        if (
            self.status == "not_established"
            or self.population_ref is None
            or self.population_content_hash is None
        ):
            raise ValueError("watched custody scans require a persisted population")
        return self


class PersistedPublishedSignatureCustodyScan(BaseModel):
    """Exact handle for a persisted watcher result."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scan_receipt_ref: core_artifacts.ArtifactRef
    scan_receipt_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    scan: PublishedSignatureCustodyScan


class PublishedSignatureCustodyResult(BaseModel):
    """Runtime return value with the receipt ref required for audit and outbox consumers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["watched", "not_established", "blocked"]
    predicate_provenance: Literal["institutionally_supplied", "synthetic_test", "not_established"]
    population_provenance: Literal["institutionally_supplied", "synthetic_test"] | None = None
    scan_receipt_ref: core_artifacts.ArtifactRef | None = None
    monitor_event_refs: tuple[core_artifacts.ArtifactRef, ...] = ()
    lifecycle_bridge_result_refs: tuple[core_artifacts.ArtifactRef, ...] = ()
    record_inspections: tuple[PublicRecordPopulationInspection, ...] = ()
    inventory_reads: tuple[PublicRecordInventoryRead, ...] = ()
    input_scope: str = "supplied_population_snapshot_and_member_artifacts"
    unresolved_by_construction: tuple[str, ...] = ("uncontrolled_public_signature_history",)
    reason: str = Field(min_length=1)


class PublishedSignatureCustodyLifecyclePublication(Protocol):
    """Narrow result returned after advisory custody lifecycle publication."""

    @property
    def lifecycle_bridge_result_ref(self) -> core_artifacts.ArtifactRef:
        """Return the persisted result of the real claim-lifecycle bridge."""


class PublishedSignatureCustodyLifecyclePublisher(Protocol):
    """Narrow runtime bridge for advisory custody events."""

    def __call__(
        self, monitor_event_ref: core_artifacts.ArtifactRef
    ) -> PublishedSignatureCustodyLifecyclePublication:
        """Persist the claim-lifecycle and control-outbox consequence for one event."""


def _population_inputs(
    snapshot: PublicSignaturePopulationSnapshot,
) -> list[core_artifacts.InputRef]:
    """Return the exact signature and packet inputs carried by a population snapshot."""

    inputs: list[core_artifacts.InputRef] = []
    for index, member in enumerate(snapshot.members):
        inputs.extend(
            (
                core_artifacts.input_ref_from_artifact_ref(
                    member.signature_ref,
                    role=f"signature[{index}]",
                ),
                core_artifacts.input_ref_from_artifact_ref(
                    member.decision_packet_ref,
                    role=f"decision_packet[{index}]",
                ),
            )
        )
    return inputs


def _assert_exact_artifact(
    store: core_artifacts.ArtifactStore,
    ref: core_artifacts.ArtifactRef,
) -> None:
    """Verify a referenced artifact exists, verifies, and agrees with its manifest identity."""

    report = store.verify(ref)
    manifest = store.get_manifest(ref)
    if (
        not report.ok
        or manifest.artifact_id != ref.artifact_id
        or manifest.kind != ref.kind
        or manifest.media_type != ref.media_type
    ):
        raise ValueError("public_signature_custody_ref_unresolvable")


def _assert_member_artifacts(
    store: core_artifacts.ArtifactStore,
    member: PublicSignaturePopulationMember,
    *,
    governed_owner: GovernedPublicRecordOwner | None,
    record_id: str | None,
) -> None:
    """Open governed refs through their current record owner, preserving ordinary CAS ACLs.

    A record ID is only a selector. The owner must re-resolve the exact current closure
    and authorize each protected CAS operation before any bytes are returned.
    """
    if record_id is None:
        if member.signature_ref.kind == "polisyos.governed_public_record":
            raise ValueError("governed_public_record_owner_binding_missing")
        _assert_exact_artifact(store, member.signature_ref)
        _assert_exact_artifact(store, member.decision_packet_ref)
        return

    from polisyos.scientist.governance.continuous.governed_public_record import (
        GovernedPublicRecordOwner,
    )

    if type(governed_owner) is not GovernedPublicRecordOwner or governed_owner.store is not store:
        raise ValueError("governed_public_record_owner_binding_missing")
    governed_owner.verify_custody_binding_artifacts(
        record_id,
        signature_ref=member.signature_ref,
        decision_packet_ref=member.decision_packet_ref,
    )


def _assert_population_member_artifacts(
    store: core_artifacts.ArtifactStore,
    snapshot: PublicSignaturePopulationSnapshot,
    *,
    governed_owner: GovernedPublicRecordOwner | None,
    governed_record_ids: tuple[str, ...],
) -> None:
    """Validate every member with its exact owner binding or ordinary store ACL."""
    if governed_record_ids and (
        len(governed_record_ids) != len(snapshot.members)
        or len(set(governed_record_ids)) != len(governed_record_ids)
    ):
        raise ValueError("governed_public_record_owner_binding_mismatch")
    if not governed_record_ids and any(
        member.signature_ref.kind == "polisyos.governed_public_record"
        for member in snapshot.members
    ):
        raise ValueError("governed_public_record_owner_binding_missing")
    for index, member in enumerate(snapshot.members):
        record_id = governed_record_ids[index] if governed_record_ids else None
        _assert_member_artifacts(
            store,
            member,
            governed_owner=governed_owner,
            record_id=record_id,
        )


def persist_public_signature_population(
    store: core_artifacts.ArtifactStore,
    *,
    population_id: str,
    population_provenance: Literal["institutionally_supplied", "synthetic_test"],
    members: tuple[PublicSignaturePopulationMember, ...],
    captured_at: datetime,
    governed_owner: GovernedPublicRecordOwner | None = None,
    governed_record_ids: tuple[str, ...] = (),
) -> PersistedPublicSignaturePopulation:
    """Persist and exactly reload one non-vacuous public-signature population."""

    snapshot = PublicSignaturePopulationSnapshot(
        population_id=population_id,
        population_provenance=population_provenance,
        members=members,
        captured_at=captured_at,
    )
    _assert_population_member_artifacts(
        store,
        snapshot,
        governed_owner=governed_owner,
        governed_record_ids=governed_record_ids,
    )
    ref = store.put_json(
        snapshot,
        core_artifacts.PutOptions(
            kind=PUBLIC_SIGNATURE_POPULATION_KIND,
            media_type="application/json",
            schema=core_artifacts.SchemaInfo(
                name=PUBLIC_SIGNATURE_POPULATION_SCHEMA_NAME,
                version=_SCHEMA_VERSION,
            ),
            inputs=_population_inputs(snapshot),
        ),
        canon_spec=_CANON,
    )
    return resolve_public_signature_population(
        store,
        ref,
        governed_owner=governed_owner,
        governed_record_ids=governed_record_ids,
    )


def resolve_public_signature_population(
    store: core_artifacts.ArtifactStore,
    ref: core_artifacts.ArtifactRef,
    *,
    governed_owner: GovernedPublicRecordOwner | None = None,
    governed_record_ids: tuple[str, ...] = (),
) -> PersistedPublicSignaturePopulation:
    """Resolve a snapshot and reject manifest, input, or canonical-byte drift."""
    from polisyos.core.artifacts import load_core_json_artifact

    raw = store.get_bytes(ref)
    report = store.verify(ref)
    manifest = store.get_manifest(ref)
    snapshot = PublicSignaturePopulationSnapshot.model_validate(
        load_core_json_artifact(store, ref, raw_payload_bytes=raw)
    )
    if (
        not report.ok
        or "sha256:" + hashlib.sha256(raw).hexdigest() != str(ref.artifact_id)
        or ref.kind != PUBLIC_SIGNATURE_POPULATION_KIND
        or ref.media_type != "application/json"
        or manifest.artifact_id != ref.artifact_id
        or manifest.kind != PUBLIC_SIGNATURE_POPULATION_KIND
        or manifest.media_type != "application/json"
        or manifest.artifact_schema
        != core_artifacts.SchemaInfo(
            name=PUBLIC_SIGNATURE_POPULATION_SCHEMA_NAME,
            version=_SCHEMA_VERSION,
        )
        or manifest.canon != core_artifacts.CanonInfo.from_spec(_CANON)
        or manifest.inputs != _population_inputs(snapshot)
        or core_canon.to_canonical_bytes(snapshot, _CANON) != raw
    ):
        raise ValueError("public_signature_population_artifact_binding_mismatch")
    _assert_population_member_artifacts(
        store,
        snapshot,
        governed_owner=governed_owner,
        governed_record_ids=governed_record_ids,
    )
    return PersistedPublicSignaturePopulation(
        population_ref=ref,
        population_content_hash="sha256:" + hashlib.sha256(raw).hexdigest(),
        snapshot=snapshot,
        governed_record_ids=governed_record_ids,
    )


def _scan_inputs(scan: PublishedSignatureCustodyScan) -> list[core_artifacts.InputRef]:
    """Return the population and monitor receipts that make one scan replayable."""

    inputs: list[core_artifacts.InputRef] = []
    if scan.population_ref is not None:
        inputs.append(
            core_artifacts.input_ref_from_artifact_ref(
                scan.population_ref,
                role="public_signature_population",
            )
        )
    inputs.extend(
        core_artifacts.input_ref_from_artifact_ref(
            ref,
            role=f"monitor_event[{index}]",
        )
        for index, ref in enumerate(scan.monitor_event_refs)
    )
    inputs.extend(
        core_artifacts.input_ref_from_artifact_ref(
            ref,
            role=f"lifecycle_bridge_result[{index}]",
        )
        for index, ref in enumerate(scan.lifecycle_bridge_result_refs)
    )
    return inputs


def persist_published_signature_custody_scan(
    store: core_artifacts.ArtifactStore,
    scan: PublishedSignatureCustodyScan,
) -> PersistedPublishedSignatureCustodyScan:
    """Persist and read back one custody result, including explicit nonreceipts."""
    from polisyos.core.artifacts import load_core_json_artifact

    ref = store.put_json(
        scan,
        core_artifacts.PutOptions(
            kind=PUBLIC_SIGNATURE_CUSTODY_SCAN_KIND,
            media_type="application/json",
            schema=core_artifacts.SchemaInfo(
                name=PUBLIC_SIGNATURE_CUSTODY_SCAN_SCHEMA_NAME,
                version=_SCHEMA_VERSION,
            ),
            inputs=_scan_inputs(scan),
        ),
        canon_spec=_CANON,
    )
    raw = store.get_bytes(ref)
    report = store.verify(ref)
    manifest = store.get_manifest(ref)
    persisted = PublishedSignatureCustodyScan.model_validate(
        load_core_json_artifact(store, ref, raw_payload_bytes=raw)
    )
    if (
        not report.ok
        or persisted != scan
        or manifest.artifact_id != ref.artifact_id
        or manifest.kind != PUBLIC_SIGNATURE_CUSTODY_SCAN_KIND
        or manifest.media_type != "application/json"
        or manifest.artifact_schema
        != core_artifacts.SchemaInfo(
            name=PUBLIC_SIGNATURE_CUSTODY_SCAN_SCHEMA_NAME,
            version=_SCHEMA_VERSION,
        )
        or manifest.canon != core_artifacts.CanonInfo.from_spec(_CANON)
        or manifest.inputs != _scan_inputs(scan)
        or core_canon.to_canonical_bytes(persisted, _CANON) != raw
    ):
        raise ValueError("published_signature_custody_scan_readback_mismatch")
    return PersistedPublishedSignatureCustodyScan(
        scan_receipt_ref=ref,
        scan_receipt_content_hash="sha256:" + hashlib.sha256(raw).hexdigest(),
        scan=persisted,
    )


class PublishedSignatureCustodyWatcher:
    """Recompute public-signature staleness and send only advisory lifecycle signals."""

    def __init__(
        self,
        *,
        store: core_artifacts.ArtifactStore,
        population_provider: PublicSignaturePopulationProvider | None = None,
        lifecycle_publisher: PublishedSignatureCustodyLifecyclePublisher,
    ) -> None:
        self._store = store
        self._population_provider = (
            population_provider or UnappointedPublicSignaturePopulationProvider()
        )
        self._lifecycle_publisher = lifecycle_publisher

    def scan_once(self, *, now: datetime | None = None) -> PublishedSignatureCustodyResult:
        """Run one fail-closed scan; a missing population remains a persisted nonreceipt."""

        scanned_at = now or datetime.now(UTC)
        population = self._population_provider.resolve()
        if isinstance(population, PublicSignaturePopulationNonReceipt):
            persisted = persist_published_signature_custody_scan(
                self._store,
                PublishedSignatureCustodyScan(
                    status="not_established",
                    scanned_at=scanned_at,
                    predicate_provenance="not_established",
                    member_count=0,
                    reason=population.reason,
                    record_inspections=population.record_inspections,
                    inventory_reads=population.inventory_reads,
                    input_scope=population.input_scope,
                    unresolved_by_construction=population.unresolved_by_construction,
                ),
            )
            return PublishedSignatureCustodyResult(
                status="not_established",
                predicate_provenance="not_established",
                scan_receipt_ref=persisted.scan_receipt_ref,
                reason=population.reason,
                record_inspections=population.record_inspections,
                inventory_reads=population.inventory_reads,
                input_scope=population.input_scope,
                unresolved_by_construction=population.unresolved_by_construction,
            )

        inventory_reads = population.inventory_reads
        input_scope = population.input_scope
        inspections = population.record_inspections
        unresolved_boundaries = population.unresolved_by_construction
        governed_record_ids = population.governed_record_ids
        governed_owner = (
            self._population_provider._admission_source
            if isinstance(
                self._population_provider,
                PublicVerificationRecordPopulationProvider,
            )
            else None
        )
        try:
            population = resolve_public_signature_population(
                self._store,
                population.population_ref,
                governed_owner=governed_owner,
                governed_record_ids=governed_record_ids,
            )
            population = population.model_copy(
                update={
                    "record_inspections": inspections,
                    "inventory_reads": inventory_reads,
                    "governed_record_ids": governed_record_ids,
                    "input_scope": input_scope,
                    "unresolved_by_construction": unresolved_boundaries,
                }
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            persisted = persist_published_signature_custody_scan(
                self._store,
                PublishedSignatureCustodyScan(
                    status="blocked",
                    scanned_at=scanned_at,
                    predicate_provenance="not_established",
                    member_count=0,
                    reason=f"public_signature_population_unresolvable:{type(exc).__name__}",
                    record_inspections=inspections,
                    inventory_reads=inventory_reads,
                    input_scope=input_scope,
                    unresolved_by_construction=unresolved_boundaries,
                ),
            )
            return PublishedSignatureCustodyResult(
                status="blocked",
                predicate_provenance="not_established",
                scan_receipt_ref=persisted.scan_receipt_ref,
                reason=persisted.scan.reason,
                record_inspections=inspections,
                inventory_reads=inventory_reads,
                input_scope=input_scope,
                unresolved_by_construction=unresolved_boundaries,
            )

        monitor_refs: list[core_artifacts.ArtifactRef] = []
        lifecycle_refs: list[core_artifacts.ArtifactRef] = []
        try:
            for index, member in enumerate(population.snapshot.members):
                record_id = governed_record_ids[index] if governed_record_ids else None
                _assert_member_artifacts(
                    self._store,
                    member,
                    governed_owner=governed_owner,
                    record_id=record_id,
                )
                if scanned_at < member.published_at + timedelta(
                    seconds=member.staleness_after_seconds
                ):
                    continue
                persisted_event = persist_governance_monitor_event(
                    self._store,
                    GovernanceMonitorEvent(
                        event_id=monitor_event_id(
                            decision_packet_ref=member.decision_packet_ref,
                            event_type="policy_context_drift",
                            reason="published_signature_custody_stale",
                            sequence=len(monitor_refs),
                        ),
                        decision_packet_ref=member.decision_packet_ref,
                        event_type="policy_context_drift",
                        severity="warning",
                        scope={"custody_subject": "published_signature"},
                        affected_claim_ids=list(member.affected_claim_ids),
                        reason=(
                            "Published signature exceeded its declared custody staleness interval."
                        ),
                        occurred_at=scanned_at,
                        advisory_posture="review_required",
                        metadata={
                            "published_signature_ref": str(member.signature_ref.artifact_id),
                            "population_provenance": population.snapshot.population_provenance,
                            "published_signature_custody": "advisory",
                        },
                    ),
                )
                monitor_refs.append(persisted_event.event_ref)
                publication = self._lifecycle_publisher(persisted_event.event_ref)
                lifecycle_refs.append(publication.lifecycle_bridge_result_ref)
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            scan = PublishedSignatureCustodyScan(
                status="blocked",
                scanned_at=scanned_at,
                predicate_provenance=population.snapshot.population_provenance,
                population_ref=population.population_ref,
                population_content_hash=population.population_content_hash,
                population_provenance=population.snapshot.population_provenance,
                member_count=len(population.snapshot.members),
                monitor_event_refs=tuple(monitor_refs),
                lifecycle_bridge_result_refs=tuple(lifecycle_refs),
                reason=f"published_signature_custody_blocked:{type(exc).__name__}",
                record_inspections=inspections,
                inventory_reads=inventory_reads,
                input_scope=input_scope,
                unresolved_by_construction=unresolved_boundaries,
            )
        else:
            scan = PublishedSignatureCustodyScan(
                status="watched",
                scanned_at=scanned_at,
                predicate_provenance=population.snapshot.population_provenance,
                population_ref=population.population_ref,
                population_content_hash=population.population_content_hash,
                population_provenance=population.snapshot.population_provenance,
                member_count=len(population.snapshot.members),
                monitor_event_refs=tuple(monitor_refs),
                lifecycle_bridge_result_refs=tuple(lifecycle_refs),
                reason="published_signature_custody_scan_completed",
                record_inspections=inspections,
                inventory_reads=inventory_reads,
                input_scope=input_scope,
                unresolved_by_construction=unresolved_boundaries,
            )
        persisted = persist_published_signature_custody_scan(self._store, scan)
        return PublishedSignatureCustodyResult(
            status=scan.status,
            predicate_provenance=scan.predicate_provenance,
            population_provenance=scan.population_provenance,
            scan_receipt_ref=persisted.scan_receipt_ref,
            monitor_event_refs=scan.monitor_event_refs,
            lifecycle_bridge_result_refs=scan.lifecycle_bridge_result_refs,
            reason=scan.reason,
            record_inspections=scan.record_inspections,
            inventory_reads=scan.inventory_reads,
            input_scope=scan.input_scope,
            unresolved_by_construction=scan.unresolved_by_construction,
        )


__all__ = [
    "PublicRecordPopulationInspection",
    "PublicRecordInventoryRead",
    "PublicVerificationRecordObservation",
    "PublicVerificationRecordPopulationProvider",
    "PublicVerificationRecordSource",
    "PersistedPublicSignaturePopulation",
    "PersistedPublishedSignatureCustodyScan",
    "PublicSignaturePopulationMember",
    "PublicSignaturePopulationNonReceipt",
    "PublicSignaturePopulationProvider",
    "PublicSignaturePopulationSnapshot",
    "PublishedSignatureCustodyResult",
    "PublishedSignatureCustodyScan",
    "PublishedSignatureCustodyWatcher",
    "StaticPublicSignaturePopulationProvider",
    "UnappointedPublicSignaturePopulationProvider",
    "persist_public_signature_population",
    "persist_published_signature_custody_scan",
    "resolve_public_signature_population",
]
