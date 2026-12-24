"""Typed boundary for idempotent, consent-scoped fresh monitoring reads."""

from __future__ import annotations

import hashlib
import math
from typing import Literal, Protocol

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.canon import CanonSpec, to_canonical_bytes


class DecisionMonitoringSourceDispatchRequest(BaseModel):
    """Bind one source read to current consent, cost, recipient, and packet."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["polisyos.decision-monitoring-source-request.v1"] = (
        "polisyos.decision-monitoring-source-request.v1"
    )
    idempotency_key: str = Field(min_length=1, max_length=300)
    decision_packet_ref: ArtifactRef
    monitoring_contract_ref: ArtifactRef
    consent_record_ref: ArtifactRef
    cost_assessment_ref: ArtifactRef
    recipient_ref: str = Field(min_length=1, max_length=300)
    tenant_id: str = Field(min_length=1, max_length=256)
    cell_id: str = Field(min_length=1, max_length=256)
    run_id: str = Field(min_length=1, max_length=256)
    decision_lineage_key: str = Field(min_length=1, max_length=300)
    consent_terms_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    scope_ref: ArtifactRef
    scope_claim_ids: tuple[str, ...] = Field(default=(), max_length=100)
    source_refs: tuple[ArtifactRef, ...] = Field(min_length=1, max_length=40)
    expected_metric_ids: tuple[str, ...] = Field(min_length=1, max_length=40)
    minimum_observed_at: AwareDatetime
    max_cost_micro_usd: int = Field(ge=0)

    @model_validator(mode="after")
    def _require_canonical_scope(self) -> DecisionMonitoringSourceDispatchRequest:
        refs = (
            self.decision_packet_ref,
            self.monitoring_contract_ref,
            self.consent_record_ref,
            self.cost_assessment_ref,
            self.scope_ref,
            *self.source_refs,
        )
        if any(ref.manifest_profile_sha256 is None for ref in refs):
            raise ValueError("decision_monitoring_source_request_requires_profiled_refs")
        source_keys = tuple(
            (str(ref.artifact_id), ref.kind, ref.media_type, ref.manifest_profile_sha256)
            for ref in self.source_refs
        )
        if len(source_keys) != len(set(source_keys)):
            raise ValueError("decision_monitoring_source_request_sources_not_unique")
        if self.expected_metric_ids != tuple(sorted(set(self.expected_metric_ids))):
            raise ValueError("decision_monitoring_source_request_metrics_not_canonical")
        if self.scope_claim_ids != tuple(sorted(set(self.scope_claim_ids))):
            raise ValueError("decision_monitoring_source_request_claims_not_canonical")
        return self

    def content_digest(self) -> str:
        """Return the request digest used for idempotency and receipt readback."""
        raw = to_canonical_bytes(self.model_dump(mode="json"), CanonSpec())
        return "sha256:" + hashlib.sha256(raw).hexdigest()


class DecisionMonitoringMetricSamples(BaseModel):
    """Current numeric samples for one authorized metric and source."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    metric_id: str = Field(min_length=1, max_length=300)
    source_ref: ArtifactRef
    values: tuple[float, ...] = Field(max_length=10_000)

    @model_validator(mode="after")
    def _require_finite_samples(self) -> DecisionMonitoringMetricSamples:
        if self.source_ref.manifest_profile_sha256 is None or any(
            not math.isfinite(value) for value in self.values
        ):
            raise ValueError("decision_monitoring_source_samples_invalid")
        return self


class DecisionMonitoringSourceRead(BaseModel):
    """Durable response from an idempotent source dispatcher."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["polisyos.decision-monitoring-source-read.v1"] = (
        "polisyos.decision-monitoring-source-read.v1"
    )
    idempotency_key: str = Field(min_length=1, max_length=300)
    request_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    decision_packet_ref: ArtifactRef
    monitoring_contract_ref: ArtifactRef
    consent_record_ref: ArtifactRef
    cost_assessment_ref: ArtifactRef
    recipient_ref: str = Field(min_length=1, max_length=300)
    tenant_id: str = Field(min_length=1, max_length=256)
    cell_id: str = Field(min_length=1, max_length=256)
    run_id: str = Field(min_length=1, max_length=256)
    decision_lineage_key: str = Field(min_length=1, max_length=300)
    consent_terms_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    scope_ref: ArtifactRef
    scope_claim_ids: tuple[str, ...] = Field(default=(), max_length=100)
    source_refs: tuple[ArtifactRef, ...] = Field(min_length=1, max_length=40)
    observed_at: AwareDatetime
    actual_cost_micro_usd: int = Field(ge=0)
    metering_status: Literal["consumer_asserted"] = "consumer_asserted"
    observations: tuple[DecisionMonitoringMetricSamples, ...] = Field(max_length=40)


class DecisionMonitoringSourceDispatcher(Protocol):
    """Perform one consented fresh read and persist its exact scoped receipt."""

    def dispatch(self, request: DecisionMonitoringSourceDispatchRequest) -> ArtifactRef:
        """Return the same durable receipt for repeated calls with one idempotency key.

        Implementations must enforce ``max_cost_micro_usd`` before external access, bind
        all request fields into the persisted receipt, and avoid a second paid read when
        the same key and digest are retried. The runtime independently checks the receipt
        and keeps currentness and provider billing at ``consumer_asserted`` until an
        independent provider verifier is configured.
        """
        ...
