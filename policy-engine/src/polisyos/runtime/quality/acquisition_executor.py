"""Fail-closed admission kernel for local-lift and live acquisition evidence.

This module is data-plane only.  It measures quarantined owner bytes, resolves
license/L5/CAS/journal evidence, derives a passport, and leaves persistence to
the catalog overlay and existing Fabric quarantine owners.  It does not build,
mutate, or simulate a policy world.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import re
import time
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal, Protocol, Self, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

import polisyos.fabric.connectors as fabric_connectors
import polisyos.fabric.data_plane as fabric_data_plane
import polisyos.fabric.ingestion as fabric_ingestion
from polisyos.common.exception_metadata import _bounded_exception_cause_nodes
from polisyos.core import artifacts, canon, contracts, scan_secret_and_pii
from polisyos.data_forge import read_api as data_forge_read_api
from polisyos.fabric.connectors import (
    _LiveAcquisitionTransportCapability as LiveAcquisitionTransportCapability,
)
from polisyos.fabric.connectors import (
    _LiveAcquisitionTransportSelection as LiveAcquisitionTransportSelection,
)
from polisyos.fabric.connectors import (
    _LiveTransportProjection as LiveTransportProjection,
)
from polisyos.fabric.connectors import (
    _LiveTransportValidationError as LiveTransportValidationError,
)

epoch_contract = contracts.epoch

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.fabric.connectors import _ConnectorRegistrationBinding
    from polisyos.runtime.http.services.control_registry_providers import (
        ControlRegistryProviders,
    )
    from polisyos.runtime.quality.acquisition_unpriced_candidate_policy import (
        CandidateUnpricedLiveContext,
    )
    from polisyos.runtime.quality.epoch_deployment import EpochDeployment
    from polisyos.runtime.quality.semantic_epoch import (
        EpochResolutionQuery,
        EpochScopeIdentity,
        PersistedSemanticEpochProductionReceipt,
        SemanticEpochService,
    )

ArtifactID = artifacts.ArtifactID
ArtifactRef = artifacts.ArtifactRef
ArtifactWriteOptions = artifacts.PutOptions
ArtifactStore = artifacts.ArtifactStore
ArtifactReader = artifacts.ArtifactReader
DataSnapshot = contracts.DataSnapshot
EvidenceBundle = contracts.EvidenceBundle
FetchRequest = fabric_connectors.FetchRequest
FetchResult = fabric_connectors.FetchResult
ResultSerializer = fabric_connectors.ResultSerializer
ConnectorManifestSpec = fabric_ingestion.ConnectorManifestSpec
DatasetFetchSpec = fabric_ingestion.DatasetFetchSpec
JournalEventRef = fabric_data_plane.JournalEventRef
MetricFieldBinding = data_forge_read_api.catalog.MetricFieldBinding
AcquisitionAuthorityEntry = data_forge_read_api.catalog.AcquisitionAuthorityEntry
ObservationProvenanceClass = data_forge_read_api.catalog.ObservationProvenanceClass
AcquisitionDatasetRegistration = data_forge_read_api.catalog.AcquisitionDatasetRegistration
ResolvedAcquisitionAuthority = data_forge_read_api.catalog.ResolvedAcquisitionAuthority
ResolvedLiveHarnessReceipt = data_forge_read_api.catalog.ResolvedLiveHarnessReceipt
LiveSourceExecutionEvidence = data_forge_read_api.catalog.LiveSourceExecutionEvidence
content_sha256 = fabric_data_plane.content_sha256
resolve_linked_request_event = fabric_data_plane.resolve_linked_request_event
resolve_raw_response_body = fabric_data_plane.resolve_raw_response_body
QuarantineRecord = fabric_data_plane.QuarantineRecord
persist_quarantine_record = fabric_data_plane.persist_quarantine_record
run_orchestrated_ingestion = fabric_data_plane.run_orchestrated_ingestion
from_canonical_bytes = canon.from_canonical_bytes
resolve_connection_config = fabric_connectors.resolve_connection_config

PASSPORT_SCHEMA_VERSION = "polisyos.runtime.acquisition_admission_passport.v2"
SCOPED_PASSPORT_SCHEMA_VERSION = "polisyos.runtime.acquisition_admission_passport.v3"
_LEGACY_PASSPORT_SCHEMA_VERSION = "polisyos.runtime.acquisition_admission_passport.v1"
ALIGNMENT_ADMISSION_FLOOR = 0.55
ALIGNMENT_DECISIVE_FLOOR = 0.8
_SHA256_PATTERN = r"^sha256:[0-9a-f]{64}$"


class LiveAcquisitionExecutionError(RuntimeError):
    """Typed refusal raised before live evidence can enter admission."""

    def __init__(self, code: str, detail: str | None = None) -> None:
        self.code = code
        self.detail = detail or code
        super().__init__(f"{code}: {self.detail}")


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class LiveCatalogExecutionConstraints(_StrictModel):
    """Bounded request-side scope for one catalog-resolved live variable."""

    country_code: str = Field(pattern=r"^[A-Z]{3}$")
    start_year: int = Field(ge=1960, le=2200)
    end_year: int = Field(ge=1960, le=2200)
    page_size: int = Field(gt=0, le=20_000)
    max_response_bytes: int = Field(gt=0)
    max_decompressed_bytes: int = Field(gt=0)
    timeout_cap_seconds: float = Field(ge=1.0)
    heartbeat_cap_seconds: float = Field(ge=0.1)

    @model_validator(mode="after")
    def _scope_is_bounded(self) -> Self:
        if self.end_year < self.start_year:
            raise ValueError("live execution year bounds are reversed")
        if self.max_decompressed_bytes > self.max_response_bytes:
            raise ValueError("decompressed response cap exceeds the raw cap")
        if self.heartbeat_cap_seconds > self.timeout_cap_seconds:
            raise ValueError("heartbeat cap exceeds the timeout cap")
        return self

    @property
    def date_start(self) -> str:
        """Return the inclusive owner request start date."""

        return f"{self.start_year:04d}-01-01"

    @property
    def date_end(self) -> str:
        """Return the inclusive owner request end date."""

        return f"{self.end_year:04d}-12-31"


class AdmissionStatus(StrEnum):
    """Passport result recomputed from all decisive evidence."""

    ADMITTED = "admitted"
    ADMITTED_DEGRADED = "admitted_degraded"
    QUARANTINED = "quarantined"


class LicenseDisposition(StrEnum):
    """Owner registry result for one source license."""

    ADMISSIBLE_OPEN = "admissible_open"
    UNCLEAR = "unclear"
    RESTRICTED = "restricted"


class MeasuredColumn(_StrictModel):
    """One column measured from the first quarantined sample."""

    name: str = Field(min_length=1)
    logical_type: str = Field(min_length=1)
    nullable: bool


class MeasuredSchemaProfile(_StrictModel):
    """Structure measured from journaled bytes, never inferred from metadata alone."""

    measurement_id: str = Field(pattern=r"^measurement:sha256:[0-9a-f]{64}$")
    dataset_id: str = Field(min_length=1)
    distribution_id: str = Field(min_length=1)
    source_profile_id: str = Field(min_length=1)
    columns: tuple[MeasuredColumn, ...] = Field(min_length=1)
    sample_row_count: int = Field(ge=0)
    sample_content_sha256: str | None = Field(default=None, pattern=_SHA256_PATTERN)
    raw_evidence_event_sha256: str = Field(pattern=_SHA256_PATTERN)
    inference_mode: Literal["measured_quarantine", "metadata_only"]
    parser_mode: str = Field(min_length=1)

    @model_validator(mode="after")
    def _measurement_identity_is_recomputed(self) -> Self:
        names = tuple(column.name for column in self.columns)
        if names != tuple(sorted(set(names))):
            raise ValueError("measured columns must be unique and sorted")
        expected = "measurement:" + content_sha256(self.identity_payload())
        if self.measurement_id != expected:
            raise ValueError("measurement identity must be recomputed")
        return self

    def identity_payload(self) -> dict[str, object]:
        """Return the projection defining this measured profile."""

        return {
            key: value
            for key, value in self.model_dump(mode="json").items()
            if key != "measurement_id"
        }


class LicenseEvidence(_StrictModel):
    """License decision resolved from a content-bound authority."""

    license_id: str = Field(min_length=1)
    normalized_license_id: str = Field(min_length=1)
    disposition: LicenseDisposition
    authority_ref: str = Field(min_length=1)
    authority_content_sha256: str = Field(pattern=_SHA256_PATTERN)

    @model_validator(mode="after")
    def _identifier_is_normalized(self) -> Self:
        if self.normalized_license_id != _normalize_license(self.license_id):
            raise ValueError("license identifier normalization must be recomputed")
        return self


class PIIScanEvidence(_StrictModel):
    """Pre-admission secret/PII scan evidence over exact raw bytes."""

    scope: Literal["connector request/response payloads"] = "connector request/response payloads"
    artifact_ref_or_route: str = Field(min_length=1)
    detector_version: str = Field(min_length=1)
    finding_kinds: tuple[str, ...]
    blocked: bool

    @model_validator(mode="after")
    def _blocked_is_recomputed(self) -> Self:
        if self.finding_kinds != tuple(sorted(set(self.finding_kinds))):
            raise ValueError("PII findings must be unique and sorted")
        if self.blocked != bool(self.finding_kinds):
            raise ValueError("PII block status must be recomputed from findings")
        return self


class L5TrustEvidence(_StrictModel):
    """L5 owner projection that caps admitted data authority."""

    family_id: str = Field(min_length=1)
    resolved: bool
    tier: str
    trust_cap: float = Field(ge=0.0, le=1.0)
    trust_multiplier: float = Field(ge=0.0, le=1.0)
    authority_ref: str
    owner_ref: str

    @model_validator(mode="after")
    def _resolved_projection_is_complete(self) -> Self:
        complete = bool(self.tier and self.authority_ref and self.owner_ref)
        if self.resolved != complete:
            raise ValueError("L5 resolution status must be recomputed from owner fields")
        return self


class SchemaValidationEvidence(_StrictModel):
    """Declared-vs-measured schema result recomputed from owner request bytes."""

    request_event_sha256: str = Field(pattern=_SHA256_PATTERN)
    request_sha256: str = Field(pattern=_SHA256_PATTERN)
    schema_contract_ref: str = Field(min_length=1)
    schema_contract_sha256: str = Field(pattern=_SHA256_PATTERN)
    authority_entry_id: str = Field(min_length=1)
    authority_registry_content_sha256: str = Field(pattern=_SHA256_PATTERN)
    drift_codes: tuple[str, ...]
    conformant: bool

    @model_validator(mode="after")
    def _conformance_is_recomputed(self) -> Self:
        if self.drift_codes != tuple(sorted(set(self.drift_codes))):
            raise ValueError("schema drift codes must be unique and sorted")
        if self.conformant != (not self.drift_codes):
            raise ValueError("schema conformance must be recomputed from drift")
        return self


class AdmissionPassport(_StrictModel):
    """Complete fail-closed passport required before any row enters L1."""

    schema_version: Literal[PASSPORT_SCHEMA_VERSION, SCOPED_PASSPORT_SCHEMA_VERSION] = (
        PASSPORT_SCHEMA_VERSION
    )
    passport_id: str = Field(pattern=r"^passport:sha256:[0-9a-f]{64}$")
    epoch_id: int = Field(gt=0)
    variable_id: str = Field(min_length=1)
    source_lane: Literal["local_lift", "live_fetch"]
    observation_class: ObservationProvenanceClass
    authority_entry_id: str = Field(min_length=1)
    source_authority_entry: AcquisitionAuthorityEntry | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    authority_provision_id: str = Field(
        pattern=r"^acquisition-authority-provision:sha256:[0-9a-f]{64}$"
    )
    authority_provision_content_sha256: str = Field(pattern=_SHA256_PATTERN)
    authority_registry_content_sha256: str = Field(pattern=_SHA256_PATTERN)
    upstream_catalog_projection_sha256: str = Field(pattern=_SHA256_PATTERN)
    baseline_content_sha256: str = Field(pattern=_SHA256_PATTERN)
    registration: AcquisitionDatasetRegistration
    measured_profile: MeasuredSchemaProfile
    field_binding: MetricFieldBinding
    raw_evidence_ref: JournalEventRef
    raw_evidence_verified: bool
    raw_artifact_id: str = Field(pattern=_SHA256_PATTERN)
    cas_evidence_verified: bool
    license_evidence: LicenseEvidence
    pii_scan: PIIScanEvidence
    source_watermark: str
    dataset_version: str
    l5_trust: L5TrustEvidence
    schema_validation: SchemaValidationEvidence
    live_source_execution: LiveSourceExecutionEvidence | None = None
    source_authority_verified: bool
    semantic_boundary_candidate_ref: ArtifactRef
    semantic_boundary_candidate_content_hash: str = Field(pattern=_SHA256_PATTERN)
    semantic_epoch_ref: str = Field(pattern=_SHA256_PATTERN)
    semantic_epoch_stamp_sha256: str = Field(pattern=_SHA256_PATTERN)
    semantic_epoch_stamp: epoch_contract.SemanticEpochStamp
    prepared_semantic_epoch_ref: ArtifactRef
    status: AdmissionStatus
    rejection_codes: tuple[str, ...]

    @model_validator(mode="after")
    def _passport_is_recomputed(self) -> Self:
        source_entry = self.source_authority_entry
        if (self.schema_version == SCOPED_PASSPORT_SCHEMA_VERSION) != (source_entry is not None):
            raise ValueError("passport source declaration requires the v3 carrier")
        if source_entry is not None and (
            source_entry.entry_id != self.authority_entry_id
            or source_entry.source_lane != self.source_lane
            or source_entry.target_variable != self.variable_id
            or source_entry.landing_dataset_id != self.registration.catalog_dataset_id
            or source_entry.landing_distribution_id != self.registration.distribution_id
            or source_entry.source_measure_scope is None
        ):
            raise ValueError("passport source declaration differs from its authority entry")
        if self.source_lane == "live_fetch":
            if self.live_source_execution is None:
                raise ValueError("live source execution evidence is required")
            live = self.live_source_execution
            if (
                live.raw_evidence_ref != self.raw_evidence_ref
                or str(live.raw_artifact_id) != self.raw_artifact_id
                or live.baseline_after_sha256 != self.baseline_content_sha256
                or live.raw_body_sha256 != self.source_watermark
                or live.normalized_result_content_sha256 != self.dataset_version
            ):
                raise ValueError("live source execution evidence must bind the passport")
        elif self.live_source_execution is not None:
            raise ValueError("local-lift passport cannot carry live execution evidence")
        if self.semantic_epoch_ref != self.semantic_epoch_stamp.epoch_ref:
            raise ValueError("passport semantic epoch ref differs from its stamp")
        expected_stamp_hash = epoch_contract.semantic_epoch_stamp_content_hash(
            self.semantic_epoch_stamp
        )
        if self.semantic_epoch_stamp_sha256 != expected_stamp_hash:
            raise ValueError("passport semantic epoch stamp hash is not recomputed")
        if (
            self.semantic_boundary_candidate_ref.kind
            != "epoch.acquisition_semantic_boundary_candidate"
            or self.semantic_boundary_candidate_ref.media_type
            != "application/vnd.polisyos.epoch+json"
            or self.prepared_semantic_epoch_ref.kind != "epoch.prepared"
            or self.prepared_semantic_epoch_ref.media_type != "application/vnd.polisyos.epoch+json"
        ):
            raise ValueError("passport semantic handshake artifact profile differs")
        expected_rejections = self.recomputed_rejection_codes()
        if self.rejection_codes != expected_rejections:
            raise ValueError("rejection codes must be recomputed from decisive evidence")
        expected_status = _derive_status(
            rejection_codes=expected_rejections,
            field_binding=self.field_binding,
            observation_class=self.observation_class,
            l5_trust=self.l5_trust,
            schema_validation=self.schema_validation,
            source_authority_verified=self.source_authority_verified,
        )
        if self.status is not expected_status:
            raise ValueError("status must be recomputed from decisive evidence")
        if self.passport_id != self.recomputed_passport_id():
            raise ValueError("passport identity must be recomputed")
        return self

    def identity_payload(self) -> dict[str, object]:
        """Return the narrow evidence projection defining passport identity."""

        return {
            key: value
            for key, value in self.model_dump(mode="json").items()
            if key not in {"passport_id", "status", "rejection_codes"}
        }

    def recomputed_passport_id(self) -> str:
        """Recompute this passport's content identity."""

        return "passport:" + content_sha256(self.identity_payload())

    def recomputed_rejection_codes(self) -> tuple[str, ...]:
        """Recompute every admission refusal from nested owner evidence."""

        return _derive_rejection_codes(
            variable_id=self.variable_id,
            observation_class=self.observation_class,
            measured_profile=self.measured_profile,
            field_binding=self.field_binding,
            raw_evidence_verified=self.raw_evidence_verified,
            cas_evidence_verified=self.cas_evidence_verified,
            license_evidence=self.license_evidence,
            pii_scan=self.pii_scan,
            source_watermark=self.source_watermark,
            dataset_version=self.dataset_version,
            l5_trust=self.l5_trust,
            schema_validation=self.schema_validation,
            source_authority_verified=self.source_authority_verified,
        )


class ActivatedSemanticEpochAdmissionReceipt(_StrictModel):
    """Exact positive bridge after owner visibility activation."""

    passport_ref: ArtifactRef
    prepared_epoch_ref: ArtifactRef
    pending_overlay_receipt_ref: ArtifactRef
    semantic_epoch_production_receipt_ref: ArtifactRef
    overlay_admission_receipt_ref: ArtifactRef
    native_membership_receipt_ref: ArtifactRef
    semantic_denominator_receipt_ref: ArtifactRef
    semantic_projection_verification_receipt_ref: ArtifactRef
    semantic_epoch_stamp: epoch_contract.SemanticEpochStamp
    activation_state: Literal["active"]


SemanticEpochAdmissionFailureCode = Literal[
    "resolver_unavailable",
    "scope_unresolved",
    "basis_mismatch",
    "query_context_mismatch",
    "epoch_ref_mismatch",
    "predicate_not_authority_grade",
]


class SemanticEpochAdmissionResolutionError(RuntimeError):
    """Typed fail-closed disposition before an epoch can become visible."""

    def __init__(self, code: SemanticEpochAdmissionFailureCode, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class _ArtifactStore(Protocol):
    def has(self, artifact_id: ArtifactID | ArtifactRef) -> bool: ...

    def get_bytes(self, artifact_id: ArtifactID | ArtifactRef) -> bytes: ...

    def get_manifest(self, artifact_id: ArtifactID | ArtifactRef) -> artifacts.ArtifactManifest: ...

    def verify(self, artifact_id: ArtifactID | ArtifactRef) -> artifacts.VerificationReport: ...

    def put_bytes(
        self,
        data: bytes,
        opts: ArtifactWriteOptions,
        *,
        return_selected_profile: bool = False,
    ) -> ArtifactRef: ...


class _PreparedSemanticEpoch(Protocol):
    prepared_epoch_ref: ArtifactRef
    prepared_content_hash: str
    query: EpochResolutionQuery
    stamp: epoch_contract.SemanticEpochStamp
    boundary_candidate_refs: tuple[ArtifactRef, ...]
    status: object

    def statement_projection(self) -> dict[str, Any]: ...


class _CatalogAcquisitionOverlay(Protocol):
    """Structural Data Forge owner seam used by the runtime orchestrator."""

    def read_admitted_prepared_epoch_ref(
        self,
        *,
        epoch_id: int,
        boundary_candidate_ref: ArtifactRef,
        artifact_store: _ArtifactStore,
    ) -> ArtifactRef | None: ...

    def admit_epoch(
        self,
        *,
        passport: AdmissionPassport,
        prepared_epoch: _PreparedSemanticEpoch,
        boundary_candidate: epoch_contract.AcquisitionSemanticBoundaryCandidate,
        artifact_store: _ArtifactStore,
        authority: _CanonicalAuthority,
    ) -> _PendingOverlayAdmissionReceipt: ...

    def emit_admitted_boundary_evidence(
        self,
        *,
        query: epoch_contract.AcquisitionBoundaryResolutionQuery,
        passport: AdmissionPassport,
        prepared_epoch: _PreparedSemanticEpoch,
        boundary_candidate: epoch_contract.AcquisitionSemanticBoundaryCandidate,
        pending_receipt: _PendingOverlayAdmissionReceipt,
        artifact_store: _ArtifactStore,
    ) -> ArtifactRef: ...

    def activate_semantic_epoch(
        self,
        *,
        pending_receipt: _PendingOverlayAdmissionReceipt,
        production_receipt: PersistedSemanticEpochProductionReceipt,
        artifact_store: _ArtifactStore,
    ) -> _ActivatedOverlayAdmissionReceipt: ...


class _PendingOverlayAdmissionReceipt(Protocol):
    receipt_ref: ArtifactRef


class _ActivatedOverlayAdmissionReceipt(Protocol):
    receipt_ref: ArtifactRef


class _CanonicalAuthority(Protocol):
    baseline_path: Path

    def resolve(self, entry_id: str) -> object: ...

    def verify_source_body(self, entry_id: str, body: bytes) -> bool: ...

    def resolve_live_harness_receipt(
        self,
        entry_id: str,
        attempt_id: str,
    ) -> object: ...

    def resolve_live_source_body(
        self,
        entry_id: str,
        evidence: object,
        artifact_store: ArtifactReader,
    ) -> bytes: ...

    def resolve_live_source_execution(
        self,
        entry_id: str,
        evidence: object,
        artifact_store: ArtifactReader,
    ) -> object: ...


class _LiveHTTPExecutionObserver:
    """Journal one exact HTTP carrier before any response interpretation."""

    def __init__(
        self,
        *,
        journal: fabric_data_plane.AppendOnlyEvidenceJournal,
        request_ref: JournalEventRef,
        authorization: fabric_data_plane.LiveExecutionAuthorization,
        artifact_store: ArtifactStore,
        transport_selection: LiveAcquisitionTransportSelection,
        transport_projection: LiveTransportProjection,
        expected_connector_id: str,
        expected_url: str,
        expected_params: Mapping[str, str],
    ) -> None:
        self.journal = journal
        self.request_ref = request_ref
        self.authorization = authorization
        self.artifact_store = artifact_store
        self.transport_selection = transport_selection
        self.transport_projection = transport_projection
        self.expected_connector_id = expected_connector_id
        self.expected_url = expected_url
        self.expected_params = dict(expected_params)
        self.started_at = time.monotonic()
        self.transport_attempt_count = 0
        self.transport_ref: JournalEventRef | None = None
        self.raw_evidence_ref: JournalEventRef | None = None
        self.raw_artifact_ref: ArtifactRef | None = None
        self.raw_body: bytes | None = None
        self.raw_status_code: int | None = None
        self._last_elapsed_seconds = 0.0

    @property
    def max_response_bytes(self) -> int:
        """Return the owner-derived encoded response limit."""

        return self.authorization.budget.max_response_bytes

    @property
    def max_decompressed_bytes(self) -> int:
        """Return the owner-derived decoded response limit."""

        return self.authorization.budget.max_decompressed_bytes

    @property
    def heartbeat_interval_seconds(self) -> float:
        """Return the owner-derived interval for in-flight waiting heartbeats."""

        return self.authorization.budget.heartbeat_interval_seconds

    @property
    def request_time_limit_seconds(self) -> float | None:
        """Apply the live operation deadline without changing the selected writer profile."""
        from polisyos.runtime.quality.acquisition_timing import (
            candidate_acquisition_remaining_seconds,
        )

        return candidate_acquisition_remaining_seconds()

    def before_request(
        self,
        connector_id: str,
        url: str,
        params: Mapping[str, str],
    ) -> None:
        """Persist every attempted transport, then enforce its exact scope."""
        from polisyos.runtime.quality.acquisition_timing import require_candidate_acquisition_time

        registry = fabric_connectors.get_registry()
        if registry is not self.transport_selection.registry:
            raise LiveAcquisitionExecutionError("live_connector_registration_drift")
        try:
            current_selection = registry._live_acquisition_transport_for(
                self.transport_selection.capability.connector_id,
                expected_binding=self.transport_selection.registration_binding,
            )
            if (
                current_selection is None
                or current_selection.registry is not self.transport_selection.registry
                or current_selection.capability is not self.transport_selection.capability
                or current_selection.component is not self.transport_selection.component
                or current_selection.component.connector_class
                is not self.transport_selection.component.connector_class
            ):
                raise LiveAcquisitionExecutionError("live_connector_registration_drift")
        except LiveAcquisitionExecutionError:
            raise
        except Exception as exc:
            raise LiveAcquisitionExecutionError(
                "live_connector_registration_drift",
                type(exc).__name__,
            ) from exc

        require_candidate_acquisition_time()
        transport_ref = self.journal.append_transport_attempt(
            attempt_id=self.authorization.attempt_id,
            request_ref=self.request_ref,
            connector_id=connector_id,
            url=url,
            params=params,
        )
        self.transport_attempt_count += 1
        if self.transport_attempt_count > self.authorization.budget.call_budget:
            raise LiveAcquisitionExecutionError(
                "live_call_budget_exceeded",
                self.authorization.attempt_id,
            )
        self.journal.append_heartbeat(
            attempt_id=self.authorization.attempt_id,
            phase="attempt_started",
            progress_bytes=0,
            elapsed_seconds=self._elapsed_seconds(),
        )
        self.transport_ref = transport_ref
        self._require_transport_scope(connector_id, url, params)

    def on_response_headers(
        self,
        connector_id: str,
        url: str,
        params: Mapping[str, str],
        status_code: int,
        response_headers: Mapping[str, str],
    ) -> None:
        """Journal the first response milestone without classifying it."""

        del status_code, response_headers
        self._require_transport_scope(connector_id, url, params)
        self.journal.append_heartbeat(
            attempt_id=self.authorization.attempt_id,
            phase="response_headers",
            progress_bytes=0,
            elapsed_seconds=self._elapsed_seconds(),
        )

    def on_waiting(
        self,
        connector_id: str,
        url: str,
        params: Mapping[str, str],
        elapsed_seconds: float,
    ) -> None:
        """Journal bounded in-flight progress before response headers arrive."""

        del elapsed_seconds
        self._require_transport_scope(connector_id, url, params)
        self.journal.append_heartbeat(
            attempt_id=self.authorization.attempt_id,
            phase="waiting",
            progress_bytes=0,
            elapsed_seconds=self._elapsed_seconds(),
        )

    def on_body_progress(
        self,
        connector_id: str,
        url: str,
        params: Mapping[str, str],
        bytes_read: int,
    ) -> None:
        """Journal monotone body progress while the authorized call is alive."""

        self._require_transport_scope(connector_id, url, params)
        self.journal.append_heartbeat(
            attempt_id=self.authorization.attempt_id,
            phase="body_progress",
            progress_bytes=bytes_read,
            elapsed_seconds=self._elapsed_seconds(),
        )

    def on_raw_response(
        self,
        connector_id: str,
        url: str,
        params: Mapping[str, str],
        status_code: int,
        response_headers: Mapping[str, str],
        body: bytes,
    ) -> None:
        """Persist exact bounded bytes to the journal before writing their CAS copy."""

        self._require_transport_scope(connector_id, url, params)
        if self.transport_ref is None:
            raise LiveAcquisitionExecutionError(
                "live_transport_attempt_missing",
                self.authorization.attempt_id,
            )
        raw_ref = self.journal.append_raw_evidence(
            attempt_id=self.authorization.attempt_id,
            request_ref=self.request_ref,
            transport_ref=self.transport_ref,
            payload=body,
            status_code=status_code,
            response_headers=response_headers,
            budget=self.authorization.budget,
        )
        raw_artifact_ref = self.artifact_store.put_bytes(
            body,
            ArtifactWriteOptions(
                kind="fabric.acquisition.raw_evidence",
                media_type="application/json",
            ),
            return_selected_profile=True,
        )
        self.raw_evidence_ref = raw_ref
        self.raw_artifact_ref = raw_artifact_ref
        self.raw_body = body
        self.raw_status_code = status_code

    def _require_transport_scope(
        self,
        connector_id: str,
        url: str,
        params: Mapping[str, str],
    ) -> None:
        normalized_params = {str(key): str(value) for key, value in params.items()}
        projected_params = self.transport_projection.params_mapping()
        if (
            connector_id != self.expected_connector_id
            or url != self.expected_url
            or normalized_params != self.expected_params
            or url != self.transport_projection.url
            or normalized_params != projected_params
        ):
            raise LiveAcquisitionExecutionError(
                "live_transport_request_drift",
                f"{connector_id}:{url}",
            )

    def _elapsed_seconds(self) -> float:
        elapsed = max(time.monotonic() - self.started_at, self._last_elapsed_seconds)
        self._last_elapsed_seconds = elapsed
        return elapsed


@dataclass(frozen=True, slots=True)
class _PreparedLiveCatalogAuthorization:
    """Owner-derived request facts shared by preparation and live execution."""

    resolved: ResolvedAcquisitionAuthority
    profile: Any
    connection_config: Any
    family_receipt: object
    harness_receipt_content_sha256: str
    request: dict[str, Any]
    schema_contract: dict[str, Any]
    authorization: fabric_data_plane.LiveExecutionAuthorization
    transport_selection: LiveAcquisitionTransportSelection
    fetch_request: FetchRequest
    transport_projection: LiveTransportProjection


def _prepare_live_catalog_authorization(
    *,
    authority: _CanonicalAuthority,
    entry_id: str,
    attempt_id: str,
    constraints: LiveCatalogExecutionConstraints,
    registry_providers: ControlRegistryProviders | None = None,
) -> _PreparedLiveCatalogAuthorization:
    """Reopen the real source and derive a bounded authorization without I/O effects."""
    from polisyos.runtime.http.services.control_registry_providers import (
        resolve_control_registry_providers,
    )

    resolved = ResolvedAcquisitionAuthority.model_validate(authority.resolve(entry_id))
    entry = resolved.entry
    registration = resolved.registration
    if entry.source_lane != "live_fetch":
        raise LiveAcquisitionExecutionError("live_source_lane_required", entry_id)
    _require_constraints_within_authority_scope(entry, constraints)
    try:
        transport_selection = fabric_connectors.get_registry()._live_acquisition_transport_for(
            registration.connector_id
        )
    except Exception as exc:
        raise LiveAcquisitionExecutionError(
            "live_transport_capability_unresolved", type(exc).__name__
        ) from exc
    if transport_selection is None:
        raise LiveAcquisitionExecutionError(
            "live_transport_capability_unresolved", registration.connector_id
        )
    if resolved.license_disposition.value != "admissible_open":
        raise LiveAcquisitionExecutionError("live_license_not_admissible", resolved.license_id)
    providers = (
        registry_providers
        if registry_providers is not None
        else resolve_control_registry_providers()
    )
    profile = providers.source_profiles.get(registration.source_profile_id)
    if profile is None:
        raise LiveAcquisitionExecutionError(
            "live_source_profile_unresolved", registration.source_profile_id
        )
    if not profile.base_url.startswith("https://"):
        raise LiveAcquisitionExecutionError("live_profile_transport_not_https", profile.profile_id)
    try:
        harness_receipt = ResolvedLiveHarnessReceipt.model_validate(
            authority.resolve_live_harness_receipt(entry_id, attempt_id)
        )
    except Exception as exc:
        raise LiveAcquisitionExecutionError(
            "live_harness_receipt_unresolved", type(exc).__name__
        ) from exc
    connection_config = resolve_connection_config(profile)
    if harness_receipt.source_profile_family != str(profile.connector_family):
        raise LiveAcquisitionExecutionError(
            "live_harness_profile_family_drift", harness_receipt.source_profile_family
        )
    if harness_receipt.connection_config_content_sha256 != content_sha256(
        connection_config.to_dict(redact=True)
    ):
        raise LiveAcquisitionExecutionError(
            "live_harness_connection_config_drift", profile.profile_id
        )
    dry_run_request = FetchRequest(dataset_id=registration.request_dataset_id)
    if harness_receipt.fetch_request_key != dry_run_request.request_key:
        raise LiveAcquisitionExecutionError(
            "live_harness_fetch_request_drift", registration.request_dataset_id
        )
    family_receipt = harness_receipt.family_receipt
    if (
        family_receipt.get("component_id") != transport_selection.component_id
        or family_receipt.get("connector_class") != transport_selection.connector_class
    ):
        raise LiveAcquisitionExecutionError("live_harness_connector_owner_drift")
    request = _live_request_projection(resolved, constraints=constraints)
    fetch_request = FetchRequest(
        dataset_id=registration.request_dataset_id,
        date_start=datetime(constraints.start_year, 1, 1, tzinfo=UTC),
        date_end=datetime(constraints.end_year, 12, 31, tzinfo=UTC),
        filters=(("country", (constraints.country_code,)),),
        page_size=constraints.page_size,
        retryable=False,
    )
    try:
        transport_projection = transport_selection.capability.project_request(
            base_url=profile.base_url.rstrip("/"),
            request=fetch_request,
        )
    except LiveTransportValidationError as exc:
        raise LiveAcquisitionExecutionError(exc.code, exc.detail) from exc
    except Exception as exc:
        raise LiveAcquisitionExecutionError(
            "live_transport_projection_invalid", type(exc).__name__
        ) from exc
    schema_contract = entry.schema_projection()
    authorization = fabric_data_plane.build_live_execution_authorization(
        attempt_id=attempt_id,
        connector_id=registration.connector_id,
        request_dataset_id=registration.request_dataset_id,
        request=request,
        schema_contract=schema_contract,
        source_profile=profile,
        baseline_sha256=resolved.baseline_content_sha256,
        family_receipt=family_receipt,
        timeout_cap_seconds=constraints.timeout_cap_seconds,
        heartbeat_cap_seconds=constraints.heartbeat_cap_seconds,
        max_response_bytes=constraints.max_response_bytes,
        max_decompressed_bytes=constraints.max_decompressed_bytes,
    )
    return _PreparedLiveCatalogAuthorization(
        resolved=resolved,
        profile=profile,
        connection_config=connection_config,
        family_receipt=family_receipt,
        harness_receipt_content_sha256=harness_receipt.receipt_content_sha256,
        request=request,
        schema_contract=schema_contract,
        authorization=authorization,
        transport_selection=transport_selection,
        fetch_request=fetch_request,
        transport_projection=transport_projection,
    )


def execute_live_catalog_acquisition(
    *,
    authority: _CanonicalAuthority,
    entry_id: str,
    attempt_id: str,
    constraints: LiveCatalogExecutionConstraints,
    journal_path: Path,
    cas_root: Path,
    artifact_store: ArtifactStore | None = None,
    cache_namespace: str | None = None,
    registry_providers: ControlRegistryProviders | None = None,
    candidate_unpriced_context: CandidateUnpricedLiveContext | None = None,
    _expected_authorization: fabric_data_plane.LiveExecutionAuthorization | None = None,
) -> LiveSourceExecutionEvidence:
    """Execute one catalog-owned variable through Fabric and return quarantine evidence.

    The function does not admit observations.  It creates the exact raw journal/CAS
    carrier and Fabric snapshot required by the independent passport owner.
    The supplied store remains the writer for Fabric ingestion and its snapshot.
    It must address ``cas_root`` because connector-cache payloads use that store.
    ``cache_namespace`` scopes the cache index independently per governed route.
    """

    if candidate_unpriced_context is not None:
        from polisyos.runtime.http.services.control.run_lifecycle import ControlPlaneService
        from polisyos.runtime.quality.acquisition_unpriced_candidate_policy import (
            CandidateUnpricedLiveContext,
        )

        if (
            type(candidate_unpriced_context) is not CandidateUnpricedLiveContext
            or type(candidate_unpriced_context.control_service) is not ControlPlaneService
            or (
                registry_providers is not None
                and registry_providers
                is not candidate_unpriced_context.control_service._registry_providers
            )
        ):
            raise LiveAcquisitionExecutionError("candidate_unpriced_context_untyped")
        registry_providers = candidate_unpriced_context.control_service._registry_providers

    prepared = _prepare_live_catalog_authorization(
        authority=authority,
        entry_id=entry_id,
        attempt_id=attempt_id,
        constraints=constraints,
        registry_providers=registry_providers,
    )
    if _expected_authorization is not None and prepared.authorization != _expected_authorization:
        raise LiveAcquisitionExecutionError("live_route_lease_authorization_drift")
    resolved = prepared.resolved
    registration = resolved.registration
    profile = prepared.profile
    base_connection_config = prepared.connection_config
    family_receipt = prepared.family_receipt
    request = prepared.request
    schema_contract = prepared.schema_contract
    authorization = prepared.authorization
    baseline_before_sha256 = resolved.baseline_content_sha256
    if candidate_unpriced_context is not None:
        from polisyos.runtime.quality.acquisition_unpriced_candidate_policy import (
            reconcile_candidate_unpriced_work,
        )

        reconcile_candidate_unpriced_work(
            control_service=candidate_unpriced_context.control_service,
            scope=candidate_unpriced_context.scope,
            policy_ref=candidate_unpriced_context.policy_ref,
            action_phase_ref=candidate_unpriced_context.action_phase_ref,
            live_authorization=authorization,
            budget_observer=candidate_unpriced_context.budget_observer,
            budget_state=candidate_unpriced_context.budget_state,
            experiment_origin=candidate_unpriced_context.experiment_origin,
        )
        # Legacy unpriced contexts remain closed. The explicit V5 experiment
        # path is admitted only when its typed current origin was independently
        # reconciled above; this does not establish a per-call USD reservation.
        if candidate_unpriced_context.experiment_origin is None:
            raise LiveAcquisitionExecutionError("candidate_unpriced_budget_scope_not_established")
    if artifact_store is None:
        raise LiveAcquisitionExecutionError("live_runtime_artifact_store_required")
    journal = fabric_data_plane.AppendOnlyEvidenceJournal(journal_path)
    request_ref = journal.append_request(attempt_id=attempt_id, request=request)
    store = artifact_store
    expected_url = prepared.transport_projection.url
    expected_params = prepared.transport_projection.params_mapping()
    observer = _LiveHTTPExecutionObserver(
        journal=journal,
        request_ref=request_ref,
        authorization=authorization,
        artifact_store=store,
        transport_selection=prepared.transport_selection,
        transport_projection=prepared.transport_projection,
        expected_connector_id=registration.connector_id,
        expected_url=expected_url,
        expected_params=expected_params,
    )
    manifest = ConnectorManifestSpec(
        datasets=[
            DatasetFetchSpec(
                connector_id=registration.connector_id,
                dataset_id=registration.request_dataset_id,
                filters={"country": [constraints.country_code]},
                date_start=constraints.date_start,
                date_end=constraints.date_end,
                retryable=False,
                page_size=constraints.page_size,
            )
        ]
    )
    from polisyos.runtime.quality.acquisition_timing import require_candidate_acquisition_time

    try:
        require_candidate_acquisition_time()
        connection_config = replace(
            base_connection_config,
            timeout_seconds=max(1, int(authorization.budget.timeout_seconds)),
            max_retries=1,
            max_connections=1,
        )
        with journal.live_acquire_permit_scope(
            authorization=authorization,
            request_ref=request_ref,
            connector_id=registration.connector_id,
            request_dataset_id=registration.request_dataset_id,
            request=request,
            schema_contract=schema_contract,
            source_profile=profile,
            baseline_sha256=baseline_before_sha256,
            family_receipt=family_receipt,
            timeout_cap_seconds=constraints.timeout_cap_seconds,
            heartbeat_cap_seconds=constraints.heartbeat_cap_seconds,
            max_response_bytes=constraints.max_response_bytes,
            max_decompressed_bytes=constraints.max_decompressed_bytes,
        ) as permit:
            evidence = _execute_authorized_live_acquisition(
                authority=authority,
                entry_id=entry_id,
                resolved=resolved,
                constraints=constraints,
                journal=journal,
                request_ref=request_ref,
                store=store,
                observer=observer,
                authorization=authorization,
                live_acquire_permit=permit,
                family_receipt=family_receipt,
                manifest=manifest,
                connection_config=connection_config,
                cas_root=cas_root,
                cache_namespace=cache_namespace,
                transport_selection=prepared.transport_selection,
                expected_fetch_request=prepared.fetch_request,
                registration_binding=prepared.transport_selection.registration_binding,
            )
        journal.append_classification(
            attempt_id=attempt_id,
            evidence_ref=evidence.raw_evidence_ref,
            classification={
                "state": "measured_pending_passport",
                "live_source_execution_content_sha256": evidence.content_sha256,
                "normalized_data_artifact_id": str(evidence.normalized_data_artifact_id),
                "response_admitted": False,
            },
        )
        journal.append_failure_terminal(
            attempt_id=attempt_id,
            request_ref=request_ref,
            raw_evidence_ref=evidence.raw_evidence_ref,
            failure_code="measured_pending_passport",
        )
        return evidence
    except Exception as exc:
        failure_code = _live_failure_code(exc)
        try:
            journal.append_failure_terminal(
                attempt_id=attempt_id,
                request_ref=request_ref,
                raw_evidence_ref=observer.raw_evidence_ref,
                failure_code=failure_code,
            )
        except Exception as terminal_exc:
            raise LiveAcquisitionExecutionError(
                "live_failure_terminal_persistence_failed",
                type(terminal_exc).__name__,
            ) from exc
        if isinstance(exc, LiveAcquisitionExecutionError):
            raise
        raise LiveAcquisitionExecutionError(
            failure_code,
            type(exc).__name__,
        ) from exc


def _execute_authorized_live_acquisition(
    *,
    authority: _CanonicalAuthority,
    entry_id: str,
    resolved: ResolvedAcquisitionAuthority,
    constraints: LiveCatalogExecutionConstraints,
    journal: fabric_data_plane.AppendOnlyEvidenceJournal,
    request_ref: JournalEventRef,
    store: ArtifactStore,
    observer: _LiveHTTPExecutionObserver,
    authorization: fabric_data_plane.LiveExecutionAuthorization,
    live_acquire_permit: object,
    family_receipt: Mapping[str, Any],
    manifest: ConnectorManifestSpec,
    connection_config: fabric_connectors.ConnectionConfig,
    cas_root: Path,
    cache_namespace: str | None,
    transport_selection: LiveAcquisitionTransportSelection,
    expected_fetch_request: FetchRequest,
    registration_binding: _ConnectorRegistrationBinding,
) -> LiveSourceExecutionEvidence:
    """Execute and independently reopen one already-authorized live carrier."""
    from polisyos.core.artifacts import (
        load_core_json_artifact,
        validate_core_model_json_artifact,
    )

    entry = resolved.entry
    attempt_id = authorization.attempt_id
    captured_result: FetchResult[Any] | None = None
    captured_page_count: int | None = None

    def _capture_result(
        connector_id: str,
        dataset_id: str,
        fetch_request: FetchRequest,
        result: FetchResult[Any],
    ) -> None:
        nonlocal captured_result, captured_page_count
        if observer.raw_evidence_ref is None or observer.raw_body is None:
            raise LiveAcquisitionExecutionError(
                "live_result_before_raw_evidence",
                attempt_id,
            )
        if captured_result is not None:
            raise LiveAcquisitionExecutionError(
                "live_result_sink_duplicate",
                attempt_id,
            )
        captured_page_count = _validate_live_result_scope(
            resolved=resolved,
            constraints=constraints,
            connector_id=connector_id,
            dataset_id=dataset_id,
            fetch_request=fetch_request,
            expected_fetch_request=expected_fetch_request,
            transport_capability=transport_selection.capability,
            result=result,
            raw_body=observer.raw_body,
            raw_status_code=observer.raw_status_code,
        )
        captured_result = result

    baseline_before_sha256 = resolved.baseline_content_sha256
    baseline_after_sha256: str | None = None

    def _owned_ingestion_store(root: Path) -> artifacts.FileSystemCAS:
        # ConnectorCacheStore requires the filesystem locator in addition to the
        # ArtifactStore protocol. Keep the actual supplied decorator and custody.
        store_root = getattr(store, "root", None)
        if store_root is None or store_root.resolve() != root.resolve():
            raise LiveAcquisitionExecutionError("live_artifact_store_backing_mismatch")
        return cast("artifacts.FileSystemCAS", store)

    from polisyos.runtime.quality.acquisition_timing import require_candidate_acquisition_time

    try:
        ingestion_result = run_orchestrated_ingestion(
            connector_manifest=manifest,
            source=f"acquisition:{entry.target_variable}",
            license_name=resolved.license_id,
            cas_root=cas_root,
            connection_config=connection_config,
            produce_snapshot=True,
            raw_result_sink=_capture_result,
            raw_http_response_observer=observer,
            _live_acquire_permit=live_acquire_permit,
            _registration_binding=registration_binding,
            cache_namespace=cache_namespace,
            ingestion_dependencies=fabric_ingestion.resolve_ingestion_dependencies(
                store_factory=_owned_ingestion_store,
            ),
        )
    except Exception as exc:
        causes, _ = _bounded_exception_cause_nodes(exc)
        if any(type(cause.error) is TimeoutError for cause in causes):
            # The connector retry owner may wrap the HTTP timeout.
            require_candidate_acquisition_time()
        raise
    finally:
        try:
            after_authority = ResolvedAcquisitionAuthority.model_validate(
                authority.resolve(entry_id)
            )
        except Exception as exc:
            raise LiveAcquisitionExecutionError(
                "live_baseline_identity_drift",
                type(exc).__name__,
            ) from exc
        baseline_after_sha256 = after_authority.baseline_content_sha256
        if baseline_after_sha256 != baseline_before_sha256:
            raise LiveAcquisitionExecutionError(
                "live_baseline_identity_drift",
                baseline_after_sha256,
            )
    if captured_result is None or captured_page_count is None:
        raise LiveAcquisitionExecutionError("live_result_sink_not_invoked", attempt_id)
    if (
        observer.raw_evidence_ref is None
        or observer.raw_artifact_ref is None
        or observer.raw_body is None
    ):
        raise LiveAcquisitionExecutionError("live_raw_evidence_missing", attempt_id)
    from polisyos.fabric.data_plane import ingestion_is_complete

    if (
        not ingestion_is_complete(ingestion_result)
        or ingestion_result.evidence_bundle_ref is None
        or ingestion_result.data_snapshot_ref is None
        or ingestion_result.datasets_fetched != 1
    ):
        raise LiveAcquisitionExecutionError(
            "live_ingestion_snapshot_missing",
            attempt_id,
        )
    if baseline_after_sha256 is None:  # pragma: no cover - finally assigns or raises
        raise LiveAcquisitionExecutionError("live_baseline_identity_drift")
    snapshot = validate_core_model_json_artifact(
        DataSnapshot,
        store,
        ingestion_result.data_snapshot_ref,
    )
    evidence_bundle = EvidenceBundle.model_validate(
        load_core_json_artifact(store, ingestion_result.evidence_bundle_ref)
    )
    if snapshot.evidence_ref != ingestion_result.evidence_bundle_ref:
        raise LiveAcquisitionExecutionError(
            "live_snapshot_evidence_ref_drift",
            attempt_id,
        )
    if evidence_bundle.sources != [snapshot.data_ref]:
        raise LiveAcquisitionExecutionError(
            "live_evidence_bundle_source_drift",
            attempt_id,
        )
    normalized_bytes = store.get_bytes(snapshot.data_ref)
    normalized_result = ResultSerializer.deserialize(normalized_bytes)
    _require_same_fetch_result(captured_result, normalized_result)
    raw_body_sha256 = "sha256:" + hashlib.sha256(observer.raw_body).hexdigest()
    transport_trace = fabric_data_plane.resolve_live_transport_trace(observer.raw_evidence_ref)
    evidence = data_forge_read_api.catalog.build_live_source_execution_evidence(
        authorization=authorization,
        family_receipt=family_receipt,
        request_ref=request_ref,
        raw_evidence_ref=observer.raw_evidence_ref,
        transport_trace=transport_trace,
        raw_artifact_id=observer.raw_artifact_ref.artifact_id,
        raw_artifact_ref=observer.raw_artifact_ref,
        evidence_bundle_ref=ingestion_result.evidence_bundle_ref,
        data_snapshot_ref=ingestion_result.data_snapshot_ref,
        normalized_data_artifact_id=snapshot.data_ref.artifact_id,
        variable_count=len(authorization.request_variables),
        page_count=captured_page_count,
        baseline_before_sha256=baseline_before_sha256,
        baseline_after_sha256=baseline_after_sha256,
        raw_body_sha256=raw_body_sha256,
        normalized_result_content_sha256=normalized_result.version.content_hash,
    )
    authority.resolve_live_source_execution(entry_id, evidence, store)
    return evidence


def _live_failure_code(exc: Exception) -> str:
    """Preserve a typed failure code or derive a syntax-safe terminal code."""

    value = getattr(exc, "code", None)
    raw = value if isinstance(value, str) and value.strip() else type(exc).__name__
    snake = re.sub(r"(?<!^)(?=[A-Z])", "_", raw)
    normalized = re.sub(r"[^a-z0-9]+", "_", snake.lower()).strip("_")
    if not normalized or not normalized[0].isalpha():
        normalized = f"failure_{normalized or 'unknown'}"
    if len(normalized) > 120:
        suffix = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]
        normalized = f"{normalized[:107].rstrip('_')}_{suffix}"
    return normalized


def _live_request_projection(
    resolved: ResolvedAcquisitionAuthority,
    *,
    constraints: LiveCatalogExecutionConstraints,
) -> dict[str, object]:
    entry = resolved.entry
    registration = resolved.registration
    return {
        "authority_entry_id": entry.entry_id,
        "authority_registry_content_sha256": resolved.registry_content_sha256,
        "variable_id": entry.target_variable,
        "request_variables": [registration.request_dataset_id],
        "source_lane": "live_fetch",
        "dataset_id": entry.landing_dataset_id,
        "distribution_id": entry.landing_distribution_id,
        "connector_id": registration.connector_id,
        "profile_id": registration.source_profile_id,
        "request_dataset_id": registration.request_dataset_id,
        "filters": {"country": [constraints.country_code]},
        "date_start": constraints.date_start,
        "date_end": constraints.date_end,
        "page_size": constraints.page_size,
        "schema_contract": entry.schema_projection(),
    }


def _require_constraints_within_authority_scope(
    entry: AcquisitionAuthorityEntry,
    constraints: LiveCatalogExecutionConstraints,
) -> None:
    if constraints.country_code not in entry.country_codes:
        raise LiveAcquisitionExecutionError(
            "live_request_outside_authority_countries",
            constraints.country_code,
        )
    try:
        owner_start, owner_end = data_forge_read_api.catalog.resolve_live_temporal_bounds(entry)
    except Exception as exc:
        raise LiveAcquisitionExecutionError(
            "live_authority_temporal_scope_invalid",
        ) from exc
    if owner_start is None or owner_end is None:
        return
    if constraints.start_year < owner_start or constraints.end_year > owner_end:
        raise LiveAcquisitionExecutionError(
            "live_request_outside_authority_period",
            f"{constraints.start_year}:{constraints.end_year}",
        )


def require_live_catalog_constraints_within_authority_scope(
    entry: AcquisitionAuthorityEntry,
    constraints: LiveCatalogExecutionConstraints,
) -> None:
    """Apply the executor's canonical owner-scope rule to supplied constraints."""

    _require_constraints_within_authority_scope(entry, constraints)


def _validate_live_result_scope(
    *,
    resolved: ResolvedAcquisitionAuthority,
    constraints: LiveCatalogExecutionConstraints,
    connector_id: str,
    dataset_id: str,
    fetch_request: FetchRequest,
    expected_fetch_request: FetchRequest,
    transport_capability: LiveAcquisitionTransportCapability,
    result: FetchResult[Any],
    raw_body: bytes,
    raw_status_code: int | None,
) -> int:
    registration = resolved.registration
    entry = resolved.entry
    if (
        connector_id != registration.connector_id
        or dataset_id != registration.request_dataset_id
        or fetch_request != expected_fetch_request
        or fetch_request.dataset_id != registration.request_dataset_id
        or dict(fetch_request.filters) != {"country": (constraints.country_code,)}
        or fetch_request.date_start != datetime(constraints.start_year, 1, 1, tzinfo=UTC)
        or fetch_request.date_end != datetime(constraints.end_year, 12, 31, tzinfo=UTC)
        or fetch_request.page_size != constraints.page_size
        or fetch_request.retryable is not False
    ):
        raise LiveAcquisitionExecutionError(
            "live_normalized_request_drift",
            registration.request_dataset_id,
        )
    try:
        response = transport_capability.validate_response(
            request=fetch_request,
            raw_body=raw_body,
            status_code=raw_status_code,
            data=result.data,
            row_count=result.row_count,
        )
    except LiveTransportValidationError as exc:
        code = (
            "live_normalized_scope_drift"
            if exc.code == "live_raw_response_row_shape_drift"
            else exc.code
        )
        if exc.code == "live_normalized_rows_unresolved":
            code = "live_normalized_rows_unresolved"
        raise LiveAcquisitionExecutionError(code, exc.detail) from exc
    schema_ref = entry.schema_contract_ref
    if not schema_ref.startswith("fabric://") or "@" not in schema_ref:
        raise LiveAcquisitionExecutionError("live_schema_contract_ref_invalid")
    schema_id, schema_version = schema_ref.removeprefix("fabric://").rsplit("@", 1)
    raw_sha256 = "sha256:" + hashlib.sha256(raw_body).hexdigest()
    if (
        result.schema_id != schema_id
        or result.schema_version != schema_version
        or result.version.content_hash != raw_sha256
        or result.has_more
        or result.next_page_token is not None
    ):
        raise LiveAcquisitionExecutionError("live_normalized_contract_drift")
    return response.page_count


def _require_same_fetch_result(
    captured: FetchResult[Any],
    persisted: FetchResult[Any],
) -> None:
    captured_bytes, captured_media_type = ResultSerializer.serialize(captured)
    persisted_bytes, persisted_media_type = ResultSerializer.serialize(persisted)
    if captured_media_type != persisted_media_type or captured_bytes != persisted_bytes:
        raise LiveAcquisitionExecutionError("live_normalized_result_drift")


def measure_quarantined_sample(
    raw_evidence_ref: JournalEventRef,
    *,
    dataset_id: str,
    distribution_id: str,
    source_profile_id: str,
) -> MeasuredSchemaProfile:
    """Measure columns and row count from exact journaled response bytes."""

    body = resolve_raw_response_body(raw_evidence_ref)
    return _measure_quarantined_body(
        body,
        raw_evidence_ref=raw_evidence_ref,
        dataset_id=dataset_id,
        distribution_id=distribution_id,
        source_profile_id=source_profile_id,
        parser_mode="owner_response_json",
    )


def _measure_quarantined_body(
    body: bytes,
    *,
    raw_evidence_ref: JournalEventRef,
    dataset_id: str,
    distribution_id: str,
    source_profile_id: str,
    parser_mode: str,
) -> MeasuredSchemaProfile:
    """Measure one quarantined carrier chosen by the canonical lane owner."""

    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("quarantined_sample_not_json") from exc
    if isinstance(payload, Mapping):
        records: list[Mapping[str, Any]] = [payload]
    elif isinstance(payload, Sequence) and not isinstance(payload, (str, bytes, bytearray)):
        records = [row for row in payload if isinstance(row, Mapping)]
        if len(records) != len(payload):
            raise ValueError("quarantined_sample_rows_not_mappings")
    else:
        raise ValueError("quarantined_sample_not_tabular")
    if not records:
        raise ValueError("quarantined_sample_empty")
    names = sorted({str(key) for row in records for key in row})
    columns = tuple(
        MeasuredColumn(
            name=name,
            logical_type=_logical_type([row.get(name) for row in records]),
            nullable=any(name not in row or row.get(name) is None for row in records),
        )
        for name in names
    )
    values: dict[str, object] = {
        "dataset_id": dataset_id,
        "distribution_id": distribution_id,
        "source_profile_id": source_profile_id,
        "columns": [column.model_dump(mode="json") for column in columns],
        "sample_row_count": len(records),
        "sample_content_sha256": f"sha256:{hashlib.sha256(body).hexdigest()}",
        "raw_evidence_event_sha256": raw_evidence_ref.event_sha256,
        "inference_mode": "measured_quarantine",
        "parser_mode": parser_mode,
    }
    return MeasuredSchemaProfile(
        measurement_id="measurement:" + content_sha256(values),
        **values,
    )


def build_metadata_schema_profile(
    *,
    dataset_id: str,
    distribution_id: str,
    source_profile_id: str,
    columns: Sequence[MeasuredColumn],
    raw_evidence_event_sha256: str,
) -> MeasuredSchemaProfile:
    """Represent an unearned metadata-only profile for fail-closed admission."""

    ordered = tuple(sorted(columns, key=lambda column: column.name))
    values: dict[str, object] = {
        "dataset_id": dataset_id,
        "distribution_id": distribution_id,
        "source_profile_id": source_profile_id,
        "columns": [column.model_dump(mode="json") for column in ordered],
        "sample_row_count": 0,
        "sample_content_sha256": None,
        "raw_evidence_event_sha256": raw_evidence_event_sha256,
        "inference_mode": "metadata_only",
        "parser_mode": "metadata_only",
    }
    return MeasuredSchemaProfile(
        measurement_id="measurement:" + content_sha256(values),
        **values,
    )


def _persist_acquisition_semantic_candidate(
    *,
    artifact_store: _ArtifactStore,
    statement: epoch_contract.AcquisitionSemanticBoundaryCandidateStatement,
) -> epoch_contract.AcquisitionSemanticBoundaryCandidate:
    """Persist and reread a candidate under the selected epoch frame profile.

    Args:
        artifact_store: Canonical artifact store used by the acquisition owner.
        statement: Producer-owned candidate projection to persist.

    Returns:
        The candidate bound to the exact selected profile emitted by this write.

    Raises:
        LiveAcquisitionExecutionError: If the store does not return the declared epoch profile.
        CanonicalProfileRefusalError: If the persisted bytes fail strict profile admission.
    """
    kind = "epoch.acquisition_semantic_boundary_candidate"
    media_type = "application/vnd.polisyos.epoch+json"
    expected_canon = epoch_contract.epoch_canon_info()
    candidate_ref = artifact_store.put_bytes(
        epoch_contract.acquisition_semantic_candidate_bytes(statement),
        ArtifactWriteOptions(
            kind=kind,
            media_type=media_type,
            canon=expected_canon,
        ),
        return_selected_profile=True,
    )
    if candidate_ref.manifest_profile_sha256 is None:
        raise LiveAcquisitionExecutionError("semantic_candidate_profile_selection_missing")
    manifest = artifact_store.get_manifest(candidate_ref)
    if (
        getattr(manifest, "kind", None) != kind
        or getattr(manifest, "media_type", None) != media_type
        or getattr(manifest, "canon", None) != expected_canon
    ):
        raise LiveAcquisitionExecutionError("semantic_candidate_epoch_profile_readback_mismatch")
    persisted = epoch_contract.load_verified_epoch_statement(
        store=artifact_store,
        ref=candidate_ref,
        expected_kind=kind,
    )
    statement_model = epoch_contract.AcquisitionSemanticBoundaryCandidateStatement
    persisted_statement = statement_model.model_validate(persisted)
    if persisted_statement != statement:
        raise LiveAcquisitionExecutionError("semantic_candidate_statement_readback_mismatch")
    return epoch_contract.AcquisitionSemanticBoundaryCandidate(
        candidate_ref=candidate_ref,
        candidate_content_hash=epoch_contract.acquisition_semantic_candidate_content_hash(
            statement
        ),
        statement=statement,
    )


def _require_semantic_handshake(
    *,
    artifact_store: _ArtifactStore,
    boundary_candidate: epoch_contract.AcquisitionSemanticBoundaryCandidate,
    prepared_epoch: _PreparedSemanticEpoch,
) -> None:
    """Reload and bind the pre-passport candidate and prepared epoch bytes."""

    if str(getattr(prepared_epoch.status, "value", prepared_epoch.status)) != "prepared":
        raise ValueError("semantic_epoch_preparation_not_established")
    if boundary_candidate.candidate_ref not in prepared_epoch.boundary_candidate_refs:
        raise ValueError("semantic_candidate_not_bound_by_prepared_epoch")
    try:
        candidate_mapping = epoch_contract.load_verified_epoch_statement(
            store=artifact_store,
            ref=boundary_candidate.candidate_ref,
            expected_kind="epoch.acquisition_semantic_boundary_candidate",
        )
    except ValueError as exc:
        raise ValueError("semantic_boundary_candidate_cas_binding_mismatch") from exc
    candidate_statement = (
        epoch_contract.AcquisitionSemanticBoundaryCandidateStatement.model_validate(
            candidate_mapping
        )
    )
    if (
        candidate_statement != boundary_candidate.statement
        or epoch_contract.acquisition_semantic_candidate_content_hash(candidate_statement)
        != boundary_candidate.candidate_content_hash
    ):
        raise ValueError("semantic_boundary_candidate_cas_binding_mismatch")
    if (
        candidate_statement.scope_identity_ref
        != prepared_epoch.query.scope_identity.scope_identity_ref
        or candidate_statement.authority_purpose != prepared_epoch.query.authority_purpose
        or candidate_statement.requested_query_context_ref
        != prepared_epoch.query.requested_query_context_ref
    ):
        raise SemanticEpochAdmissionResolutionError(
            "query_context_mismatch",
            "semantic candidate belongs to another prepared query",
        )
    try:
        prepared_mapping = epoch_contract.load_verified_epoch_statement(
            store=artifact_store,
            ref=prepared_epoch.prepared_epoch_ref,
            expected_kind="epoch.prepared",
        )
    except ValueError as exc:
        raise ValueError("prepared_semantic_epoch_cas_binding_mismatch") from exc
    raw_stamp = prepared_mapping.get("stamp")
    if not isinstance(raw_stamp, Mapping):
        raise SemanticEpochAdmissionResolutionError(
            "basis_mismatch",
            "prepared epoch stamp is absent or malformed",
        )
    predicate_class = raw_stamp.get("predicate_provenance_class")
    if predicate_class in {
        "consumer_asserted",
        "institutionally_supplied",
        "not_established",
    }:
        raise SemanticEpochAdmissionResolutionError(
            "predicate_not_authority_grade",
            f"prepared epoch predicate class is {predicate_class}",
        )
    try:
        stamp = epoch_contract.SemanticEpochStamp.model_validate(raw_stamp)
        manifest_mapping = epoch_contract.load_verified_epoch_statement(
            store=artifact_store,
            ref=stamp.semantic_manifest_ref,
            expected_kind="epoch.semantic_manifest",
        )
        epoch_runtime = importlib.import_module("polisyos.runtime.quality.semantic_epoch")
        manifest = epoch_runtime.SemanticEpochManifest.model_validate(manifest_mapping)
    except (AttributeError, ImportError, TypeError, ValueError) as exc:
        raise SemanticEpochAdmissionResolutionError(
            "basis_mismatch",
            "prepared epoch manifest basis is not verified",
        ) from exc
    if stamp.epoch_ref != manifest.epoch_ref:
        raise SemanticEpochAdmissionResolutionError(
            "epoch_ref_mismatch",
            "prepared epoch stamp does not identify its semantic manifest",
        )
    if stamp.semantic_manifest_hash != manifest.manifest_content_hash:
        raise SemanticEpochAdmissionResolutionError(
            "basis_mismatch",
            "prepared epoch stamp carries another manifest content hash",
        )
    expected_mapping = prepared_epoch.statement_projection()
    if epoch_contract.canonical_epoch_bytes(
        prepared_mapping
    ) != epoch_contract.canonical_epoch_bytes(
        expected_mapping
    ) or prepared_epoch.prepared_content_hash != epoch_contract.epoch_semantic_content_hash(
        domain="polisyos.epoch.prepared.v1",
        value=expected_mapping,
    ):
        raise ValueError("prepared_semantic_epoch_cas_binding_mismatch")


def build_admission_passport(
    *,
    epoch_id: int,
    raw_evidence_ref: JournalEventRef,
    artifact_store: _ArtifactStore,
    raw_artifact_id: str,
    authority: _CanonicalAuthority,
    boundary_candidate: epoch_contract.AcquisitionSemanticBoundaryCandidate,
    prepared_epoch: _PreparedSemanticEpoch,
    live_source_execution: LiveSourceExecutionEvidence | None = None,
) -> AdmissionPassport:
    """Resolve canonical owners and derive a measured admission passport."""

    _require_semantic_handshake(
        artifact_store=artifact_store,
        boundary_candidate=boundary_candidate,
        prepared_epoch=prepared_epoch,
    )

    try:
        body = resolve_raw_response_body(raw_evidence_ref)
        request_event = resolve_linked_request_event(raw_evidence_ref)
    except Exception as exc:
        raise ValueError("raw_evidence_ref_unresolved") from exc
    request = request_event.get("request")
    if not isinstance(request, Mapping):
        raise ValueError("acquisition_request_contract_missing")
    entry_id = str(request.get("authority_entry_id") or "")
    if not entry_id:
        raise ValueError("acquisition_authority_entry_missing")
    try:
        resolved = ResolvedAcquisitionAuthority.model_validate(authority.resolve(entry_id))
    except Exception as exc:
        raise ValueError("acquisition_authority_unresolved") from exc
    entry = resolved.entry
    data_forge_read_api.catalog.verify_declared_source_geography(
        entry, connector_id=resolved.registration.connector_id, raw_body=body
    )
    if entry.source_lane == "live_fetch":
        if live_source_execution is None:
            raise ValueError("live_source_execution_evidence_required")
        try:
            normalized_body = authority.resolve_live_source_body(
                entry_id,
                live_source_execution,
                artifact_store,
            )
        except Exception as exc:
            raise ValueError("live_source_execution_unresolved") from exc
        measured_profile = _measure_quarantined_body(
            normalized_body,
            raw_evidence_ref=raw_evidence_ref,
            dataset_id=entry.landing_dataset_id,
            distribution_id=entry.landing_distribution_id,
            source_profile_id=resolved.registration.source_profile_id,
            parser_mode="fabric_normalized_fetch_result",
        )
    else:
        if live_source_execution is not None:
            raise ValueError("local_lift_live_execution_evidence_forbidden")
        measured_profile = measure_quarantined_sample(
            raw_evidence_ref,
            dataset_id=entry.landing_dataset_id,
            distribution_id=entry.landing_distribution_id,
            source_profile_id=resolved.registration.source_profile_id,
        )
    schema_validation = _validate_request_and_measured_schema(
        request_event=request_event,
        request=request,
        measured_profile=measured_profile,
        resolved=resolved,
    )
    source_authority_verified = bool(
        schema_validation.conformant
        and (
            live_source_execution is not None
            if entry.source_lane == "live_fetch"
            else authority.verify_source_body(entry_id, body)
        )
    )
    raw_verified = True
    cas_verified = _cas_bytes_match(
        artifact_store,
        artifact_id=raw_artifact_id,
        expected=body,
    )
    scan = scan_secret_and_pii(
        body,
        scope="connector request/response payloads",
        artifact_ref_or_route=raw_evidence_ref.event_sha256,
        redact=False,
        block_on_findings=True,
    )
    detector_version = scan.reports[0].detector_version if scan.reports else "owner_scan_unresolved"
    pii_evidence = PIIScanEvidence(
        artifact_ref_or_route=raw_evidence_ref.event_sha256,
        detector_version=detector_version,
        finding_kinds=tuple(sorted(scan.finding_kinds)),
        blocked=scan.has_findings,
    )
    license_id = resolved.license_id
    normalized_license = _normalize_license(license_id)
    license_evidence = LicenseEvidence(
        license_id=license_id,
        normalized_license_id=normalized_license,
        disposition=LicenseDisposition(resolved.license_disposition.value),
        authority_ref=resolved.license_authority_ref,
        authority_content_sha256=resolved.license_authority_content_sha256,
    )
    l5_evidence = L5TrustEvidence(
        family_id=resolved.l5_trust.family_id,
        resolved=True,
        tier=resolved.l5_trust.tier,
        trust_cap=resolved.l5_trust.trust_cap,
        trust_multiplier=resolved.l5_trust.trust_multiplier,
        authority_ref=resolved.l5_trust.authority_ref,
        owner_ref=resolved.l5_trust.owner_ref,
    )
    observation_class = data_forge_read_api.catalog.resolve_source_observation_class(resolved)
    body_sha = f"sha256:{hashlib.sha256(body).hexdigest()}"
    dataset_version = (
        live_source_execution.normalized_result_content_sha256
        if live_source_execution is not None
        else resolved.upstream_catalog_projection_sha256
    )
    values: dict[str, object] = {
        "schema_version": PASSPORT_SCHEMA_VERSION,
        "epoch_id": epoch_id,
        "variable_id": entry.target_variable,
        "source_lane": entry.source_lane,
        "observation_class": observation_class,
        "authority_entry_id": entry.entry_id,
        "authority_provision_id": resolved.authority_provision_id,
        "authority_provision_content_sha256": (resolved.authority_provision_content_sha256),
        "authority_registry_content_sha256": resolved.registry_content_sha256,
        "upstream_catalog_projection_sha256": (resolved.upstream_catalog_projection_sha256),
        "baseline_content_sha256": resolved.baseline_content_sha256,
        "registration": resolved.registration,
        "measured_profile": measured_profile,
        "field_binding": resolved.field_binding,
        "raw_evidence_ref": raw_evidence_ref,
        "raw_evidence_verified": raw_verified,
        "raw_artifact_id": raw_artifact_id,
        "cas_evidence_verified": cas_verified,
        "license_evidence": license_evidence,
        "pii_scan": pii_evidence,
        "source_watermark": body_sha,
        "dataset_version": dataset_version,
        "l5_trust": l5_evidence,
        "schema_validation": schema_validation,
        "live_source_execution": live_source_execution,
        "source_authority_verified": source_authority_verified,
        "semantic_boundary_candidate_ref": boundary_candidate.candidate_ref,
        "semantic_boundary_candidate_content_hash": (boundary_candidate.candidate_content_hash),
        "semantic_epoch_ref": prepared_epoch.stamp.epoch_ref,
        "semantic_epoch_stamp_sha256": epoch_contract.semantic_epoch_stamp_content_hash(
            prepared_epoch.stamp
        ),
        "semantic_epoch_stamp": prepared_epoch.stamp,
        "prepared_semantic_epoch_ref": prepared_epoch.prepared_epoch_ref,
    }
    declared_scope = entry.source_measure_scope
    if declared_scope is not None and any(
        value is not None
        for value in (
            declared_scope.jurisdiction_ref,
            declared_scope.time_period_basis,
            declared_scope.source_geography_id,
            declared_scope.geography_ref,
        )
    ):
        # The whole typed entry lets later readers recompute its content-bound
        # identity; a scope copied from the model request cannot substitute for it.
        values["schema_version"] = SCOPED_PASSPORT_SCHEMA_VERSION
        values["source_authority_entry"] = entry
    rejection_codes = _derive_rejection_codes(
        variable_id=entry.target_variable,
        observation_class=observation_class,
        measured_profile=measured_profile,
        field_binding=resolved.field_binding,
        raw_evidence_verified=raw_verified,
        cas_evidence_verified=cas_verified,
        license_evidence=license_evidence,
        pii_scan=pii_evidence,
        source_watermark=body_sha,
        dataset_version=dataset_version,
        l5_trust=l5_evidence,
        schema_validation=schema_validation,
        source_authority_verified=source_authority_verified,
    )
    status = _derive_status(
        rejection_codes=rejection_codes,
        field_binding=resolved.field_binding,
        observation_class=observation_class,
        l5_trust=l5_evidence,
        schema_validation=schema_validation,
        source_authority_verified=source_authority_verified,
    )
    identity_payload = {key: _json_value(value) for key, value in values.items()}
    return AdmissionPassport(
        passport_id="passport:" + content_sha256(identity_payload),
        **values,
        status=status,
        rejection_codes=rejection_codes,
    )


def admit_acquisition_with_semantic_epoch(
    *,
    epoch_id: int,
    raw_evidence_ref: JournalEventRef,
    artifact_store: _ArtifactStore,
    authority: _CanonicalAuthority,
    overlay: _CatalogAcquisitionOverlay,
    epoch_service: SemanticEpochService,
    epoch_query: EpochResolutionQuery,
    live_source_execution: LiveSourceExecutionEvidence | None = None,
) -> ActivatedSemanticEpochAdmissionReceipt | PersistedSemanticEpochProductionReceipt:
    """Run the real two-phase acquisition bridge and preserve typed negatives."""

    from polisyos.runtime.quality.semantic_epoch import PreparedSemanticEpoch

    raw_body = resolve_raw_response_body(raw_evidence_ref)
    raw_artifact_id = ArtifactID(f"sha256:{hashlib.sha256(raw_body).hexdigest()}")
    if not artifact_store.has(raw_artifact_id):
        raise ValueError("raw_cas_evidence_unresolved")
    source_artifact_id = (
        raw_artifact_id
        if live_source_execution is None
        else ArtifactID(str(live_source_execution.normalized_data_artifact_id))
    )
    source_manifest = artifact_store.get_manifest(source_artifact_id)
    source_payload = artifact_store.get_bytes(source_artifact_id)
    source_report = artifact_store.verify(source_artifact_id)
    if live_source_execution is None:
        source_ref = ArtifactRef(
            artifact_id=source_artifact_id,
            kind=str(getattr(source_manifest, "kind", "")),
            media_type=str(getattr(source_manifest, "media_type", "")),
        )
    else:
        from polisyos.core.artifacts import (
            artifact_manifest_profile_sha256,
            validate_core_model_json_artifact,
        )

        live_snapshot = validate_core_model_json_artifact(
            DataSnapshot,
            artifact_store,
            live_source_execution.data_snapshot_ref,
        )
        source_ref = live_snapshot.data_ref
    if (
        not bool(getattr(source_report, "ok", False))
        or f"sha256:{hashlib.sha256(source_payload).hexdigest()}" != str(source_artifact_id)
        or getattr(source_manifest, "artifact_id", None) != source_artifact_id
        or source_ref.artifact_id != source_artifact_id
        or source_ref.kind != str(getattr(source_manifest, "kind", ""))
        or source_ref.media_type != str(getattr(source_manifest, "media_type", ""))
        or (
            live_source_execution is not None
            and (
                live_snapshot.evidence_ref != live_source_execution.evidence_bundle_ref
                or source_ref.manifest_profile_sha256 is None
                or source_ref.manifest_profile_sha256
                != artifact_manifest_profile_sha256(source_manifest)
            )
        )
    ):
        raise ValueError("semantic_candidate_source_record_unverified")
    native_query = epoch_service.acquisition_owner_query(query=epoch_query)
    if (
        native_query.scope_identity_ref != epoch_query.scope_identity.scope_identity_ref
        or native_query.authority_purpose != epoch_query.authority_purpose
        or native_query.requested_query_context_ref != epoch_query.requested_query_context_ref
    ):
        raise SemanticEpochAdmissionResolutionError(
            "query_context_mismatch",
            "acquisition owner query belongs to another epoch request",
        )
    statement = epoch_contract.AcquisitionSemanticBoundaryCandidateStatement(
        source_record_ref=source_ref,
        source_record_content_hash=str(source_artifact_id),
        scope_identity_ref=native_query.scope_identity_ref,
        authority_purpose=native_query.authority_purpose,
        valid_effect_coordinate_ref=native_query.valid_effect_coordinate_ref,
        visibility_knowledge_cutoff_ref=(native_query.visibility_knowledge_cutoff_ref),
        purpose_admission_cutoff_ref=native_query.purpose_admission_cutoff_ref,
        requested_query_context_ref=native_query.requested_query_context_ref,
    )
    candidate = _persist_acquisition_semantic_candidate(
        artifact_store=artifact_store,
        statement=statement,
    )
    candidate_ref = candidate.candidate_ref
    prepared_ref = overlay.read_admitted_prepared_epoch_ref(
        epoch_id=epoch_id,
        boundary_candidate_ref=candidate_ref,
        artifact_store=artifact_store,
    )
    if prepared_ref is None:
        prepared = epoch_service.prepare_acquisition_candidate(
            query=epoch_query,
            candidate_ref=candidate_ref,
        )
    else:
        prepared_mapping = epoch_contract.load_verified_epoch_statement(
            store=artifact_store, ref=prepared_ref, expected_kind="epoch.prepared"
        )
        prepared = PreparedSemanticEpoch.model_validate(
            {
                **prepared_mapping,
                "prepared_epoch_ref": prepared_ref.model_dump(mode="json"),
                "prepared_content_hash": epoch_contract.epoch_semantic_content_hash(
                    domain="polisyos.epoch.prepared.v1", value=prepared_mapping
                ),
            }
        )
        if prepared.query != epoch_query or prepared.boundary_candidate_refs != (candidate_ref,):
            raise SemanticEpochAdmissionResolutionError(
                "basis_mismatch", "owner-held prepared epoch belongs to another request"
            )
    passport = build_admission_passport(
        epoch_id=epoch_id,
        raw_evidence_ref=raw_evidence_ref,
        artifact_store=artifact_store,
        raw_artifact_id=str(raw_artifact_id),
        authority=authority,
        boundary_candidate=candidate,
        prepared_epoch=prepared,
        live_source_execution=live_source_execution,
    )
    pending = overlay.admit_epoch(
        passport=passport,
        prepared_epoch=prepared,
        boundary_candidate=candidate,
        artifact_store=artifact_store,
        authority=authority,
    )
    admitted_ref = overlay.emit_admitted_boundary_evidence(
        query=native_query,
        passport=passport,
        prepared_epoch=prepared,
        boundary_candidate=candidate,
        pending_receipt=pending,
        artifact_store=artifact_store,
    )
    production = epoch_service.finalize_admitted_epoch(
        prepared_epoch_ref=prepared.prepared_epoch_ref,
        admitted_boundary_evidence_ref=admitted_ref,
    )
    if production.requested_query_context_ref != prepared.stamp.requested_query_context_ref:
        raise SemanticEpochAdmissionResolutionError(
            "query_context_mismatch",
            "epoch production receipt belongs to another prepared query",
        )
    if (
        production.status in {"appended", "no_change"}
        and production.epoch_ref != prepared.stamp.epoch_ref
    ):
        raise SemanticEpochAdmissionResolutionError(
            "epoch_ref_mismatch",
            "positive epoch production receipt identifies another epoch",
        )
    if production.status not in {"appended", "no_change"}:
        return production
    activated = overlay.activate_semantic_epoch(
        pending_receipt=pending,
        production_receipt=production,
        artifact_store=artifact_store,
    )
    admitted_mapping = epoch_contract.load_verified_epoch_statement(
        store=artifact_store,
        ref=admitted_ref,
        expected_kind="epoch.admitted_acquisition_boundary_evidence",
    )
    admitted = epoch_contract.AdmittedAcquisitionBoundaryEvidence.model_validate(admitted_mapping)
    return ActivatedSemanticEpochAdmissionReceipt(
        passport_ref=admitted.passport_ref,
        prepared_epoch_ref=prepared.prepared_epoch_ref,
        pending_overlay_receipt_ref=pending.receipt_ref,
        semantic_epoch_production_receipt_ref=production.receipt_ref,
        overlay_admission_receipt_ref=activated.receipt_ref,
        native_membership_receipt_ref=admitted.native_membership_receipt_ref,
        semantic_denominator_receipt_ref=admitted.semantic_denominator_receipt_ref,
        semantic_projection_verification_receipt_ref=(
            admitted.semantic_projection_verification_receipt_ref
        ),
        semantic_epoch_stamp=prepared.stamp,
        activation_state="active",
    )


def admit_acquisition_with_production_semantic_epoch(
    *,
    repo_root: Path,
    epoch_id: int,
    raw_evidence_ref: JournalEventRef,
    artifact_store: ArtifactStore,
    authority: _CanonicalAuthority,
    overlay_path: Path,
    epoch_history_root: Path,
    epoch_scope_identity: EpochScopeIdentity,
    authority_purpose: str,
    valid_effect_coordinate_evidence_ref: ArtifactRef,
    visibility_knowledge_cutoff_evidence_ref: ArtifactRef,
    purpose_admission_cutoff_evidence_ref: ArtifactRef,
    facet_source_refs: Mapping[str, ArtifactRef],
    live_source_execution: LiveSourceExecutionEvidence | None = None,
    epoch_deployment: EpochDeployment | None = None,
    source_owner_root: Path | None = None,
) -> ActivatedSemanticEpochAdmissionReceipt | PersistedSemanticEpochProductionReceipt:
    """Compose and invoke the production epoch adapter without policy self-admission.

    Operational paths and evidence selectors are explicit inputs. An optional
    source-owner root selects the existing L5 data owner separately from the
    code checkout; it does not by itself grant authority. All semantic
    coordinate digests are independently recomputed. A factory-produced
    deployment may supply the existing native policy producer and verifier;
    absent deployment or owner retains the unallocated refusal.
    """

    import polisyos.runtime.quality.chronology_qualification as chronology_qualification
    import polisyos.runtime.quality.semantic_epoch as epoch_runtime
    from polisyos.runtime.quality.epoch_deployment import EpochDeployment
    from polisyos.runtime.quality.semantic_epoch_store import (
        FileSemanticEpochHistoryRepository,
    )
    from polisyos.runtime.quality.substrate_registry import (
        DEFAULT_L3_LEX_KG_PATH,
        current_catalog_serving_source,
        default_substrate_catalog_paths,
        load_l5_catalog_authority,
    )

    root = repo_root.resolve()
    # Data ownership follows the serving source; epoch registries stay code-root owned.
    effective_source_owner_root = source_owner_root
    active_catalog_source = current_catalog_serving_source()
    if (
        effective_source_owner_root is None
        and active_catalog_source is not None
        and active_catalog_source.repo_root == root
    ):
        effective_source_owner_root = active_catalog_source.source_owner_root
    boundary_path = (
        root / "architecture/policy_design_case/layer3_gy_epoch_boundary_source_registry.json"
    )
    facet_path = root / "architecture/policy_design_case/layer3_gy_semantic_facet_registry.json"
    lex_store: Any | None = None
    try:
        boundary_registry = epoch_runtime.load_boundary_registry(boundary_path)
        facet_registry = epoch_runtime.load_facet_registry(facet_path)
        if set(facet_source_refs) != {
            row.source_binding_ref for row in facet_registry.registrations
        }:
            raise SemanticEpochAdmissionResolutionError(
                "resolver_unavailable",
                "semantic facet source-binding denominator differs",
            )
        l5_paths = default_substrate_catalog_paths(
            root,
            source_owner_root=effective_source_owner_root,
        )
        l5_owner = load_l5_catalog_authority(
            l5_paths,
            repo_root=root,
            source_owner_root=effective_source_owner_root,
            scope_relation_artifacts=artifact_store,
        )
        from polisyos.lex.knowledge import LegalKnowledgeStore

        lex_path = root / DEFAULT_L3_LEX_KG_PATH
        lex_store = LegalKnowledgeStore(
            lex_path,
            lex_path.parent,
            canonical_db_ref_path=DEFAULT_L3_LEX_KG_PATH,
        )
        overlay = data_forge_read_api.catalog.CatalogAcquisitionOverlay(
            authority.baseline_path,
            overlay_path,
        )
        overlay.initialize()
        history = FileSemanticEpochHistoryRepository(
            root=epoch_history_root,
            artifacts=artifact_store,
        )
    except SemanticEpochAdmissionResolutionError:
        raise
    except (ImportError, KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        raise SemanticEpochAdmissionResolutionError(
            "resolver_unavailable",
            type(exc).__name__,
        ) from exc
    runtime_scope = ExitStack()
    try:
        if epoch_deployment is not None:
            if type(epoch_deployment) is not EpochDeployment:
                raise TypeError("epoch admission requires a factory-produced deployment")
            runtime_scope.enter_context(
                epoch_deployment.composition_scope(
                    runtime_artifact_store=artifact_store
                    if epoch_deployment._state().store is not None
                    else None
                )
            )
        try:
            query = epoch_runtime.build_epoch_resolution_query_from_evidence(
                artifact_store=artifact_store,
                scope_identity=epoch_scope_identity,
                authority_purpose=authority_purpose,
                valid_effect_coordinate_evidence_ref=(valid_effect_coordinate_evidence_ref),
                visibility_knowledge_cutoff_evidence_ref=(visibility_knowledge_cutoff_evidence_ref),
                purpose_admission_cutoff_evidence_ref=(purpose_admission_cutoff_evidence_ref),
            )
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            raise SemanticEpochAdmissionResolutionError(
                "basis_mismatch",
                type(exc).__name__,
            ) from exc
        policy_owner = None
        if epoch_deployment is not None:
            if type(epoch_deployment) is not EpochDeployment:
                raise TypeError("epoch admission requires a factory-produced deployment")
            epoch_deployment.attestation_state()
            policy_owner = epoch_deployment._state().chronology_policy_owner
        chronology_adapter = (
            epoch_runtime.SemanticEpochQualificationAdapter(
                history=history,
                artifacts=artifact_store,
                policy_owner=policy_owner,
            )
            if policy_owner is not None
            else epoch_runtime.SemanticEpochQualificationAdapter.from_unallocated_policy_authority(
                history=history,
                artifacts=artifact_store,
            )
        )
        service = epoch_runtime.SemanticEpochService(
            boundary_registry=boundary_registry,
            boundary_adapters={
                "l5_schema_regime": epoch_runtime.L5EpochBoundaryOwnerAdapter(
                    owner=l5_owner,
                    artifacts=artifact_store,
                ),
                "lex_amendment_window": epoch_runtime.LexEpochBoundaryOwnerAdapter(
                    owner=lex_store,
                    artifacts=artifact_store,
                ),
                "catalog_acquisition": (
                    epoch_runtime.CatalogAcquisitionEpochBoundaryOwnerAdapter(
                        owner=overlay,
                        artifacts=artifact_store,
                    )
                ),
            },
            facet_registry=facet_registry,
            facet_provider=epoch_runtime.ArtifactSemanticFacetProvider(
                artifacts=artifact_store,
                source_refs=facet_source_refs,
            ),
            history=history,
            artifact_store=artifact_store,
            qualification_consumer=(
                chronology_qualification.QualificationConsumer.from_deployment(epoch_deployment)
                if epoch_deployment is not None and policy_owner is not None
                else (
                    chronology_qualification.QualificationConsumer.from_unallocated_policy_authority()
                )
            ),
            chronology_adapter=chronology_adapter,
        )
        try:
            return admit_acquisition_with_semantic_epoch(
                epoch_id=epoch_id,
                raw_evidence_ref=raw_evidence_ref,
                artifact_store=artifact_store,
                authority=authority,
                overlay=overlay,
                epoch_service=service,
                epoch_query=query,
                live_source_execution=live_source_execution,
            )
        except SemanticEpochAdmissionResolutionError:
            raise
        except ValueError as exc:
            raise SemanticEpochAdmissionResolutionError(
                "scope_unresolved",
                type(exc).__name__,
            ) from exc
    finally:
        runtime_scope.close()
        if lex_store is not None:
            lex_store.close()


def _read_activated_native_chronology_projection(
    *,
    artifact_store: ArtifactStore,
    ref: ArtifactRef,
) -> contracts.chronology.NativeChronologyProjectionStatement:
    """Resolve the chronology owner's exact persisted projection and manifest view."""
    from polisyos.runtime.quality.semantic_epoch import (
        _load_owner_projection_mapping,
        _selected_cas_ref_matches_owner_projection,
    )

    if (
        ref.kind != "core.chronology.native_projection"
        or ref.media_type != "application/octet-stream"
    ):
        raise ValueError("activation chronology projection reference profile differs")
    selected, mapping = _load_owner_projection_mapping(artifact_store, ref)
    if not _selected_cas_ref_matches_owner_projection(selected, ref):
        raise ValueError("activation chronology projection selection differs")
    return contracts.chronology.NativeChronologyProjectionStatement.model_validate(mapping)


def resolve_activated_semantic_epoch_admission(
    *,
    receipt: ActivatedSemanticEpochAdmissionReceipt,
    artifact_store: ArtifactStore,
    overlay: data_forge_read_api.catalog.CatalogAcquisitionOverlay,
    authority: _CanonicalAuthority,
    epoch_deployment: EpochDeployment | None = None,
) -> data_forge_read_api.catalog.OverlayAdmissionReceipt:
    """Revalidate current source owners and replay native qualification evidence.

    The returned count comes from the catalog's reconciled physical membership,
    with source observations rederived through the current authority owner.
    Reading never activates a pending epoch; missing native verifier custody
    cannot be replaced by a positive statement stored in CAS.
    """
    from polisyos.core import security
    from polisyos.runtime.quality.chronology_qualification import QualificationConsumer
    from polisyos.runtime.quality.semantic_epoch import (
        SemanticEpochProductionReceipt,
        _native_projection_requalification_matches,
        _selected_cas_ref_matches_owner_projection,
        _verify_epoch_production_chronology_chain,
    )

    chronology = contracts.chronology

    def read(ref: ArtifactRef, model: type[BaseModel]) -> BaseModel:
        from polisyos.core.artifacts import load_core_json_frame_records

        if model is chronology.NativeChronologyProjectionStatement:
            return _read_activated_native_chronology_projection(
                artifact_store=artifact_store, ref=ref
            )
        if model is SemanticEpochProductionReceipt:
            expected_kind = "epoch.production_receipt"
            expected_media_type = "application/vnd.polisyos.epoch-production-receipt+json"
        elif model is epoch_contract.AdmittedAcquisitionBoundaryEvidence:
            expected_kind = "epoch.admitted_acquisition_boundary_evidence"
            expected_media_type = "application/vnd.polisyos.epoch+json"
        else:
            raise ValueError("activation evidence model is not supported")
        if ref.kind != expected_kind or ref.media_type != expected_media_type:
            raise ValueError("activation evidence reference profile differs")
        expected_inputs = (
            epoch_contract._ExactManifestInputClosure(())
            if model is epoch_contract.AdmittedAcquisitionBoundaryEvidence
            else epoch_contract._PayloadDerivedManifestInputClosure(
                "semantic epoch production receipt", "multiset"
            )
        )
        profile_manifest = epoch_contract._preflight_core_manifest_profile(
            store=artifact_store,
            selector=ref,
            expected_kind=expected_kind,
            expected_media_type=expected_media_type,
            expected_canon=epoch_contract.epoch_canon_info(),
            expected_schema=None,
            require_selected_profile=True,
            expected_inputs=expected_inputs,
        )
        raw = artifact_store.get_bytes(ref)
        manifest = artifact_store.get_manifest(ref)
        if manifest != profile_manifest:
            raise ValueError("activation evidence manifest changed after profile preflight")
        if (
            not artifact_store.verify(ref).ok
            or f"sha256:{hashlib.sha256(raw).hexdigest()}" != str(ref.artifact_id)
            or manifest.artifact_id != ref.artifact_id
            or manifest.kind != ref.kind
            or manifest.media_type != ref.media_type
        ):
            raise ValueError("activation evidence CAS binding differs")
        if model is SemanticEpochProductionReceipt:
            frames = chronology._split_framed_records(raw)
            if len(frames) != 1:
                raise ValueError("activation production receipt frame denominator differs")
            production = model.model_validate(
                load_core_json_frame_records(artifact_store, ref, raw_payload_bytes=raw)[0]
            )
            expected_raw = chronology._frame_record(
                epoch_contract.canonical_epoch_bytes(production.statement_projection())
            )
            if expected_raw != raw:
                raise ValueError("activation production receipt canonical bytes differ")
            expected_production_inputs = (
                epoch_contract._semantic_epoch_production_receipt_input_refs(production)
            )
            if not epoch_contract._epoch_owner_manifest_inputs_match(
                manifest.inputs, expected_production_inputs
            ):
                raise ValueError("activation production receipt input closure differs")
            return production
        return security.parse_canonical_statement(raw, model)

    try:
        receipt = ActivatedSemanticEpochAdmissionReceipt.model_validate(
            receipt.model_dump(mode="python")
        )
        production = read(
            receipt.semantic_epoch_production_receipt_ref,
            SemanticEpochProductionReceipt,
        )
        if not isinstance(production, SemanticEpochProductionReceipt):
            raise ValueError("activation production receipt type differs")
        admitted = read(
            production.admitted_boundary_evidence_ref,
            epoch_contract.AdmittedAcquisitionBoundaryEvidence,
        )
        if not isinstance(admitted, epoch_contract.AdmittedAcquisitionBoundaryEvidence):
            raise ValueError("activation admitted boundary evidence type differs")
        passport_mapping = epoch_contract.load_verified_epoch_statement(
            store=artifact_store,
            ref=admitted.passport_ref,
            expected_kind="epoch.acquisition_passport_snapshot",
        )
        passport = AdmissionPassport.model_validate(passport_mapping)
        if (
            admitted.passport_ref != receipt.passport_ref
            or admitted.passport_content_hash != content_sha256(passport_mapping)
            or admitted.prepared_epoch_ref != receipt.prepared_epoch_ref
            or admitted.pending_overlay_receipt_ref != receipt.pending_overlay_receipt_ref
            or admitted.native_membership_receipt_ref != receipt.native_membership_receipt_ref
            or admitted.semantic_denominator_receipt_ref != receipt.semantic_denominator_receipt_ref
            or admitted.semantic_projection_verification_receipt_ref
            != receipt.semantic_projection_verification_receipt_ref
            or admitted.semantic_epoch_stamp != receipt.semantic_epoch_stamp
            or passport.epoch_id != admitted.epoch_id
        ):
            raise ValueError("activated admission passport owner binding differs")
        activated = overlay.read_activated_semantic_epoch_admission(
            receipt_ref=receipt.overlay_admission_receipt_ref,
            artifact_store=artifact_store,
            passport=passport,
            authority=authority,
        )
        if (
            production.status not in {"appended", "no_change"}
            or production.chronology_projection_ref is None
            or epoch_deployment is None
            or activated.semantic_epoch_stamp != receipt.semantic_epoch_stamp
            or activated.prepared_semantic_epoch_ref != receipt.prepared_epoch_ref
            or activated.pending_overlay_receipt_ref != receipt.pending_overlay_receipt_ref
            or activated.semantic_epoch_production_receipt_ref
            != receipt.semantic_epoch_production_receipt_ref
            or production.prepared_epoch_ref != receipt.prepared_epoch_ref
            or production.epoch_ref != receipt.semantic_epoch_stamp.epoch_ref
            or production.requested_query_context_ref
            != receipt.semantic_epoch_stamp.requested_query_context_ref
            or production.admitted_boundary_evidence_ref != activated.admitted_boundary_evidence_ref
        ):
            raise ValueError("activation production or native owner binding differs")
        for field in (
            "passport_ref",
            "prepared_epoch_ref",
            "pending_overlay_receipt_ref",
            "native_membership_receipt_ref",
            "semantic_denominator_receipt_ref",
            "semantic_projection_verification_receipt_ref",
            "semantic_epoch_stamp",
        ):
            if getattr(admitted, field) != getattr(receipt, field):
                raise ValueError("activated admission bridge evidence differs")
        projection = read(
            production.chronology_projection_ref,
            chronology.NativeChronologyProjectionStatement,
        )
        if not isinstance(projection, chronology.NativeChronologyProjectionStatement):
            raise ValueError("native projection type differs")

        class RecordedCandidate:
            def reconcile_candidate(
                self, request: contracts.chronology.NativeChronologyQuery
            ) -> contracts.chronology.NativeChronologyCandidate:
                candidate = (
                    projection.reconciliation.owner_context.owner_qualified_candidate.candidate
                )
                if candidate.query != request:
                    raise ValueError("recorded projection query differs")
                return candidate

        query = projection.reconciliation.owner_context.query
        if (
            query.domain.family != "epoch"
            or query.domain.proof_domain != "semantic_epoch"
            or query.requested_cutoff_ref != production.epoch_ref
            or query.requested_query_context_ref != production.requested_query_context_ref
        ):
            raise ValueError("projection belongs to another semantic epoch")
        with epoch_deployment.composition_scope(runtime_artifact_store=artifact_store):
            attestation = epoch_deployment.attestation_state()
            qualified = QualificationConsumer.from_deployment(epoch_deployment).qualify(
                adapter=RecordedCandidate(), request=query
            )
            if not isinstance(qualified, chronology.NativeChronologyQualified):
                raise ValueError("native qualification replay did not qualify production evidence")
            if (
                qualified.projection_receipt.artifact_ref != production.chronology_projection_ref
                or qualified.persisted_proof.artifact_ref != production.chronology_bundle_ref
                or qualified.persisted_proof.verifier_result_ref
                != production.chronology_verification_ref
            ):
                # The active deployment can refresh custody without reproducing
                # historical proof locators. Reverify that exact stored chain.
                def current_qualification(
                    selected_ref: ArtifactRef,
                    statement: contracts.chronology.NativeChronologyProjectionStatement,
                ) -> contracts.chronology.NativeChronologyQualified:
                    if statement != projection or not _selected_cas_ref_matches_owner_projection(
                        selected_ref, production.chronology_projection_ref
                    ):
                        raise ValueError("activation chronology projection selection differs")
                    return qualified

                historical = _verify_epoch_production_chronology_chain(
                    artifact_store,
                    production.statement_projection(),
                    native_projection_qualifier=current_qualification,
                    native_projection_requalification_matches=(
                        lambda ref, statement, fresh: _native_projection_requalification_matches(
                            store=artifact_store,
                            selected_projection_ref=ref,
                            persisted=statement,
                            fresh=fresh,
                            deployment=epoch_deployment,
                        )
                    ),
                )
                if historical is None:
                    raise ValueError("native qualification requires the exact historical chain")
            if epoch_deployment.attestation_state() != attestation:
                raise ValueError("native qualification deployment changed during readback")
        return activated
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        raise SemanticEpochAdmissionResolutionError(
            "basis_mismatch", "activated epoch readback: " + str(exc)
        ) from exc


def revalidate_admission_passport(
    passport: AdmissionPassport,
    *,
    artifact_store: ArtifactReader,
    authority: _CanonicalAuthority,
) -> AdmissionPassport:
    """Resolve decisive owners again immediately before overlay admission."""

    try:
        body = resolve_raw_response_body(passport.raw_evidence_ref)
    except Exception as exc:
        raise ValueError("raw_evidence_ref_unresolved") from exc
    if not passport.raw_evidence_verified:
        raise ValueError("raw_evidence_not_verified")
    if not _cas_bytes_match(
        artifact_store,
        artifact_id=passport.raw_artifact_id,
        expected=body,
    ):
        raise ValueError("raw_cas_evidence_unresolved")
    if not passport.cas_evidence_verified:
        raise ValueError("raw_cas_evidence_not_verified")
    if (
        passport.measured_profile.raw_evidence_event_sha256
        != passport.raw_evidence_ref.event_sha256
    ):
        raise ValueError("measured_profile_event_drift")
    scan = scan_secret_and_pii(
        body,
        scope="connector request/response payloads",
        artifact_ref_or_route=passport.raw_evidence_ref.event_sha256,
        redact=False,
        block_on_findings=True,
    )
    if tuple(sorted(scan.finding_kinds)) != passport.pii_scan.finding_kinds:
        raise ValueError("pii_scan_evidence_drift")
    try:
        resolved = ResolvedAcquisitionAuthority.model_validate(
            authority.resolve(passport.authority_entry_id)
        )
    except Exception as exc:
        raise ValueError("acquisition_authority_unresolved") from exc
    if (
        resolved.authority_provision_id != passport.authority_provision_id
        or resolved.authority_provision_content_sha256
        != passport.authority_provision_content_sha256
        or resolved.registry_content_sha256 != passport.authority_registry_content_sha256
        or resolved.baseline_content_sha256 != passport.baseline_content_sha256
        or resolved.upstream_catalog_projection_sha256
        != passport.upstream_catalog_projection_sha256
        or resolved.registration != passport.registration
        or resolved.field_binding != passport.field_binding
        or resolved.entry.source_lane != passport.source_lane
        or (
            passport.source_authority_entry is not None
            and resolved.entry != passport.source_authority_entry
        )
    ):
        raise ValueError("acquisition_authority_drift")
    data_forge_read_api.catalog.verify_declared_source_geography(
        resolved.entry, connector_id=resolved.registration.connector_id, raw_body=body
    )
    if (
        data_forge_read_api.catalog.resolve_source_observation_class(resolved)
        is not passport.observation_class
    ):
        raise ValueError("source_provenance_drift")
    if passport.source_lane == "live_fetch":
        if passport.live_source_execution is None:
            raise ValueError("live_source_execution_evidence_required")
        try:
            measurement_body = authority.resolve_live_source_body(
                passport.authority_entry_id,
                passport.live_source_execution,
                artifact_store,
            )
        except Exception as exc:
            raise ValueError("live_source_execution_unresolved") from exc
        source_authority_verified = True
    else:
        if passport.live_source_execution is not None:
            raise ValueError("local_lift_live_execution_evidence_forbidden")
        measurement_body = body
        source_authority_verified = authority.verify_source_body(
            passport.authority_entry_id,
            body,
        )
    measurement_sha = f"sha256:{hashlib.sha256(measurement_body).hexdigest()}"
    if passport.measured_profile.sample_content_sha256 != measurement_sha:
        raise ValueError("measured_profile_content_drift")
    raw_body_sha = f"sha256:{hashlib.sha256(body).hexdigest()}"
    if passport.source_watermark != raw_body_sha:
        raise ValueError("source_watermark_content_drift")
    if (
        resolved.license_id != passport.license_evidence.license_id
        or resolved.license_disposition.value != passport.license_evidence.disposition.value
        or resolved.license_authority_ref != passport.license_evidence.authority_ref
        or resolved.license_authority_content_sha256
        != passport.license_evidence.authority_content_sha256
    ):
        raise ValueError("license_authority_drift")
    l5_projection = (
        resolved.l5_trust.family_id,
        resolved.l5_trust.tier,
        resolved.l5_trust.trust_cap,
        resolved.l5_trust.trust_multiplier,
        resolved.l5_trust.authority_ref,
        resolved.l5_trust.owner_ref,
    )
    embedded_l5 = (
        passport.l5_trust.family_id,
        passport.l5_trust.tier,
        passport.l5_trust.trust_cap,
        passport.l5_trust.trust_multiplier,
        passport.l5_trust.authority_ref,
        passport.l5_trust.owner_ref,
    )
    if l5_projection != embedded_l5:
        raise ValueError("l5_trust_evidence_drift")
    request_event = resolve_linked_request_event(passport.raw_evidence_ref)
    request = request_event.get("request")
    if not isinstance(request, Mapping):
        raise ValueError("acquisition_request_contract_missing")
    schema_validation = _validate_request_and_measured_schema(
        request_event=request_event,
        request=request,
        measured_profile=passport.measured_profile,
        resolved=resolved,
    )
    if schema_validation != passport.schema_validation:
        raise ValueError("schema_validation_evidence_drift")
    if source_authority_verified != passport.source_authority_verified:
        raise ValueError("source_authority_evidence_drift")
    return AdmissionPassport.model_validate(passport.model_dump(mode="python"))


def persist_acquisition_quarantine(
    artifact_store: object,
    *,
    passport: AdmissionPassport,
    raw_payload: object,
) -> object:
    """Persist a refused passport through Fabric's existing quarantine owner."""

    validated = AdmissionPassport.model_validate(passport.model_dump(mode="python"))
    if validated.status is not AdmissionStatus.QUARANTINED:
        raise ValueError("only quarantined passports may enter the quarantine owner")
    reason = validated.rejection_codes[0] if validated.rejection_codes else "passport_quarantined"
    record = QuarantineRecord.new(
        reason=reason,
        severity="error",
        source="runtime.acquisition_executor",
        schema_version=validated.schema_version,
        downstream_impacts=("L1_admission_blocked",),
        context={
            "passport_id": validated.passport_id,
            "epoch_id": validated.epoch_id,
            "variable_id": validated.variable_id,
            "rejection_codes": list(validated.rejection_codes),
        },
    )
    return persist_quarantine_record(
        artifact_store,
        record=record,
        raw_payload=raw_payload,
        input_artifact_ids=(validated.raw_artifact_id,),
    )


def _validate_request_and_measured_schema(
    *,
    request_event: Mapping[str, object],
    request: Mapping[str, object],
    measured_profile: MeasuredSchemaProfile,
    resolved: object,
) -> SchemaValidationEvidence:
    authority = ResolvedAcquisitionAuthority.model_validate(resolved)
    entry = authority.entry
    drift: set[str] = set()
    expected_request = {
        "authority_entry_id": entry.entry_id,
        "authority_registry_content_sha256": authority.registry_content_sha256,
        "variable_id": entry.target_variable,
        "source_lane": entry.source_lane,
        "dataset_id": entry.landing_dataset_id,
        "distribution_id": entry.landing_distribution_id,
        "connector_id": authority.registration.connector_id,
        "profile_id": authority.registration.source_profile_id,
        "request_dataset_id": authority.registration.request_dataset_id,
    }
    for field, expected in expected_request.items():
        if request.get(field) != expected:
            drift.add(f"request_{field}_drift")
    declared_schema = request.get("schema_contract")
    expected_schema = entry.schema_projection()
    if declared_schema != expected_schema:
        drift.add("request_schema_contract_drift")
    declared_columns = {column.name: column for column in entry.schema_columns}
    measured_columns = {column.name: column for column in measured_profile.columns}
    for name in sorted(declared_columns.keys() - measured_columns.keys()):
        drift.add(f"declared_field_missing:{name}")
    for name in sorted(measured_columns.keys() - declared_columns.keys()):
        drift.add(f"unexpected_response_field:{name}")
    for name in sorted(declared_columns.keys() & measured_columns.keys()):
        declared = declared_columns[name]
        measured = measured_columns[name]
        if measured.logical_type not in declared.logical_types:
            drift.add(f"logical_type_drift:{name}")
        if measured.nullable and not declared.nullable:
            drift.add(f"nullability_drift:{name}")
    request_sha = content_sha256(request)
    if request_event.get("request_sha256") != request_sha:
        drift.add("request_content_hash_drift")
    schema_sha = content_sha256(expected_schema)
    return SchemaValidationEvidence(
        request_event_sha256=content_sha256(request_event),
        request_sha256=request_sha,
        schema_contract_ref=entry.schema_contract_ref,
        schema_contract_sha256=schema_sha,
        authority_entry_id=entry.entry_id,
        authority_registry_content_sha256=authority.registry_content_sha256,
        drift_codes=tuple(sorted(drift)),
        conformant=not drift,
    )


def _derive_rejection_codes(
    *,
    variable_id: str,
    observation_class: ObservationProvenanceClass,
    measured_profile: MeasuredSchemaProfile,
    field_binding: MetricFieldBinding,
    raw_evidence_verified: bool,
    cas_evidence_verified: bool,
    license_evidence: LicenseEvidence,
    pii_scan: PIIScanEvidence,
    source_watermark: str,
    dataset_version: str,
    l5_trust: L5TrustEvidence,
    schema_validation: SchemaValidationEvidence,
    source_authority_verified: bool,
) -> tuple[str, ...]:
    codes: set[str] = set()
    if not raw_evidence_verified:
        codes.add("raw_evidence_unresolved")
    if not cas_evidence_verified:
        codes.add("raw_cas_evidence_unresolved")
    if (
        measured_profile.inference_mode != "measured_quarantine"
        or measured_profile.sample_row_count <= 0
        or measured_profile.sample_content_sha256 is None
    ):
        codes.add("measured_profile_required")
    measured_fields = {column.name for column in measured_profile.columns}
    if field_binding.raw_field not in measured_fields:
        codes.add("raw_field_not_measured")
    if field_binding.dataset_id != measured_profile.dataset_id:
        codes.add("field_binding_dataset_mismatch")
    if field_binding.distribution_id != measured_profile.distribution_id:
        codes.add("field_binding_distribution_mismatch")
    if field_binding.canonical_variable != variable_id:
        codes.add("field_binding_canonical_variable_mismatch")
    if not field_binding.raw_unit or not field_binding.canonical_unit:
        codes.add("unit_evidence_missing")
    units_differ = field_binding.raw_unit != field_binding.canonical_unit
    if (
        units_differ and field_binding.unit_transform == "identity"
    ) or not field_binding.unit_transform_ref:
        codes.add("unit_transform_uncertified")
    if field_binding.calibrated_alignment_confidence < ALIGNMENT_ADMISSION_FLOOR:
        codes.add("alignment_confidence_below_owner_floor")
    if license_evidence.disposition is not LicenseDisposition.ADMISSIBLE_OPEN:
        codes.add("license_not_admissible")
    if pii_scan.blocked:
        codes.add("pii_scan_blocked")
    if not source_watermark.strip():
        codes.add("source_watermark_missing")
    if not dataset_version.strip():
        codes.add("dataset_version_missing")
    if not l5_trust.resolved or l5_trust.trust_cap <= 0.0:
        codes.add("l5_trust_unresolved")
    if not schema_validation.conformant:
        codes.update(f"schema:{code}" for code in schema_validation.drift_codes)
    if not source_authority_verified:
        codes.add("source_authority_unverified")
    codes.update(derive_observation_provenance_rejections(observation_class))
    if field_binding.is_proxy and observation_class is ObservationProvenanceClass.OBSERVED:
        codes.add("proxy_cannot_masquerade_as_observed")
    if observation_class is ObservationProvenanceClass.PROXY and not field_binding.is_proxy:
        codes.add("proxy_class_without_proxy_edge")
    if field_binding.is_proxy and field_binding.proxy_penalty <= 0.0:
        codes.add("proxy_penalty_missing")
    return tuple(sorted(codes))


def derive_observation_provenance_rejections(
    observation_class: ObservationProvenanceClass,
) -> tuple[str, ...]:
    """Derive fail-closed observed-overlay rejections from provenance class."""

    provenance = ObservationProvenanceClass(observation_class)
    if provenance is ObservationProvenanceClass.DERIVED:
        return ("derived_cannot_enter_observed_overlay",)
    if provenance is ObservationProvenanceClass.MODEL_OUTPUT:
        return ("model_output_not_observation",)
    return ()


def _derive_status(
    *,
    rejection_codes: Sequence[str],
    field_binding: MetricFieldBinding,
    observation_class: ObservationProvenanceClass,
    l5_trust: L5TrustEvidence,
    schema_validation: SchemaValidationEvidence,
    source_authority_verified: bool,
) -> AdmissionStatus:
    if rejection_codes or not schema_validation.conformant or not source_authority_verified:
        return AdmissionStatus.QUARANTINED
    if (
        field_binding.is_proxy
        or observation_class is ObservationProvenanceClass.PROXY
        or field_binding.calibrated_alignment_confidence < ALIGNMENT_DECISIVE_FLOOR
        or l5_trust.trust_cap < 1.0
        or l5_trust.trust_multiplier < 1.0
    ):
        return AdmissionStatus.ADMITTED_DEGRADED
    return AdmissionStatus.ADMITTED


def _cas_bytes_match(
    artifact_store: ArtifactReader,
    *,
    artifact_id: str,
    expected: bytes,
) -> bool:
    try:
        parsed = ArtifactID.model_validate(artifact_id)
        return artifact_store.has(parsed) and artifact_store.get_bytes(parsed) == expected
    except Exception:
        return False


def _normalize_license(value: str) -> str:
    return value.strip().lower().replace("_", "-")


def _logical_type(values: Sequence[object]) -> str:
    kinds: set[str] = set()
    for value in values:
        if value is None:
            continue
        if isinstance(value, bool):
            kinds.add("boolean")
        elif isinstance(value, int):
            kinds.add("integer")
        elif isinstance(value, float):
            kinds.add("number")
        elif isinstance(value, str):
            kinds.add("string")
        elif isinstance(value, Mapping):
            kinds.add("object")
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            kinds.add("array")
        else:
            kinds.add(type(value).__name__)
    if not kinds:
        return "null"
    if kinds <= {"integer", "number"}:
        return "number" if "number" in kinds else "integer"
    return next(iter(kinds)) if len(kinds) == 1 else "mixed[" + ",".join(sorted(kinds)) + "]"


def _json_value(value: object) -> object:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_json_value(item) for item in value]
    return value


__all__ = [
    "ALIGNMENT_ADMISSION_FLOOR",
    "ALIGNMENT_DECISIVE_FLOOR",
    "PASSPORT_SCHEMA_VERSION",
    "SCOPED_PASSPORT_SCHEMA_VERSION",
    "ActivatedSemanticEpochAdmissionReceipt",
    "AdmissionPassport",
    "AdmissionStatus",
    "L5TrustEvidence",
    "LicenseDisposition",
    "MeasuredColumn",
    "MeasuredSchemaProfile",
    "ObservationProvenanceClass",
    "PIIScanEvidence",
    "SemanticEpochAdmissionResolutionError",
    "admit_acquisition_with_production_semantic_epoch",
    "admit_acquisition_with_semantic_epoch",
    "build_admission_passport",
    "build_metadata_schema_profile",
    "derive_observation_provenance_rejections",
    "measure_quarantined_sample",
    "persist_acquisition_quarantine",
    "require_live_catalog_constraints_within_authority_scope",
    "resolve_activated_semantic_epoch_admission",
    "revalidate_admission_passport",
]
