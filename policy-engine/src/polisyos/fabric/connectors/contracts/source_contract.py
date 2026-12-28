"""SourceContract v2 models for the Fabric contracted source platform."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, ClassVar, Final, Literal, Protocol, overload

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from polisyos.core.canon import content_hash as compute_content_hash
from polisyos.fabric.numerics.finite import ensure_unit_interval
from polisyos.fabric.quality.processing_guarantees import (
    ProcessingGuarantee,
    ProcessingGuaranteeContract,
    default_processing_contract_for_connector,
)

# Existing runtime reflection commitment (AD-E02-FABRIC-REFLECTION-01; FABRIC-TC001-006).
from polisyos.ir.connectors import ConnectorMetadataSpec  # noqa: TC001
from polisyos.ir.model_layer.canon import CanonSpec, to_canonical_bytes

from .contract import CONTRACT_ID_PATTERN, ConnectorSchemaContract
from .schema import DataSchema, FieldSpec, SchemaType, SchemaVersion

SOURCE_CONTRACT_SCHEMA_VERSION = "fabric.source_contract.v2"
SOURCE_CONTRACT_FIELD_SET_HASH_PROFILE: Final = "fabric.source_contract.field_sets.v1"

SourceStatus = Literal["draft", "active", "deprecated", "sunset"]
SourceTrustTier = Literal[
    "institutional",
    "government",
    "community",
    "vendor",
    "internal",
    "synthetic",
    "unknown",
]
CalibrationStatus = Literal["measured", "heuristic", "declared", "unknown"]
Classification = Literal[
    "public",
    "internal",
    "confidential",
    "regulated_pii",
    "sensitive_policy_legal_signal",
]
_CLASSIFICATION_ADAPTER: TypeAdapter[Classification] = TypeAdapter(Classification)

PIITier = Literal["none", "low", "moderate", "high", "regulated"]
TenantScope = Literal["shared_public", "tenant_isolated", "restricted"]
DecisionRole = Literal["decision", "telemetry", "layout", "debug"]
FieldRedaction = Literal["none", "masked", "redacted", "aggregate_only", "denied"]

_CLASSIFICATION_RANK: dict[str, int] = {
    "public": 0,
    "internal": 1,
    "confidential": 2,
    "sensitive_policy_legal_signal": 3,
    "regulated_pii": 4,
}


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _version_token(value: str | SchemaVersion) -> str:
    return str(value)


class SourceContractSource(BaseModel):
    """Identity and profile routing for a production source surface."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    connector_id: str = Field(..., min_length=1, max_length=256)
    dataset_pattern: str = Field(..., min_length=1, max_length=512)
    profile_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]*$")
    source_name: str = Field(default="", max_length=256)
    source_organization: str = Field(default="", max_length=256)
    source_url: str | None = Field(default=None, max_length=2048)


class SourceContractSchema(BaseModel):
    """Schema contract view compatible with ConnectorSchemaContract."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_id: str | None = Field(default=None, min_length=1, max_length=256)
    schema_version: str | None = Field(default=None, pattern=r"^\d+\.\d+(\.\d+)?$")
    fields: tuple[FieldSpec, ...] = Field(default=())
    schema_contract_ref: str | None = Field(default=None, max_length=512)
    compatibility_status: Literal[
        "contracted",
        "template_only",
        "pending_profile_specific_schema",
    ] = "contracted"

    @classmethod
    def from_connector_schema_contract(
        cls,
        contract: ConnectorSchemaContract,
        *,
        snapshot_ref: str = "schemas/snapshots/fabric/connector_contract_registry.json",
    ) -> SourceContractSchema:
        """Build the SourceContract schema block from an existing schema contract."""

        return cls(
            schema_id=contract.schema.schema_id,
            schema_version=_version_token(contract.schema_version),
            fields=contract.schema.fields,
            schema_contract_ref=f"{snapshot_ref}#/contracts/{contract.contract_id}",
            compatibility_status="contracted",
        )

    def to_data_schema(
        self,
        *,
        source: str = "",
        description: str = "",
    ) -> DataSchema:
        """Convert a fully-specified SourceContract schema block to DataSchema."""

        if not self.schema_id or not self.schema_version or not self.fields:
            raise ValueError("schema_id, schema_version, and fields are required")
        return DataSchema(
            schema_id=self.schema_id,
            version=SchemaVersion.parse(self.schema_version),
            fields=self.fields,
            source=source,
            description=description,
        )

    @property
    def has_schema_evidence(self) -> bool:
        return bool(self.schema_contract_ref or (self.schema_id and self.fields))


class SourceMetricDefinition(BaseModel):
    """Semantic metric definition carried by a source contract."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    metric_id: str = Field(..., min_length=1, max_length=256)
    description: str = Field(default="", max_length=1024)
    unit: str | None = Field(default=None, max_length=128)
    canonical_field: str | None = Field(default=None, max_length=256)


class SourceContractSemantics(BaseModel):
    """Domain and canonical semantic IDs for source outputs."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    domain: str = Field(..., pattern=r"^[a-z][a-z0-9_]*$")
    metric_definitions: tuple[SourceMetricDefinition, ...] = Field(default=())
    canonical_ids: tuple[str, ...] = Field(default=())


class SourceFieldAccessPolicy(BaseModel):
    """Field-level access and redaction contract for SourceContract v2."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    field_id: str = Field(..., min_length=1, max_length=256)
    decision_role: DecisionRole = "decision"
    classification: Classification = "public"
    pii_tier: PIITier = "none"
    tenant_scope: TenantScope = "shared_public"
    redaction: FieldRedaction = "none"
    policy_ref: str | None = Field(default=None, max_length=512)
    reason: str = Field(
        default="Field inherits source-level public access policy.",
        min_length=1,
        max_length=512,
    )

    @field_validator("decision_role", mode="before")
    @classmethod
    def _reject_unknown_decision_role(cls, value: object) -> object:
        if value == "unknown":
            raise ValueError("field access decision_role must not be unknown")
        return value

    @model_validator(mode="after")
    def _validate_policy_reference(self) -> SourceFieldAccessPolicy:
        if (
            self.classification != "public"
            or self.pii_tier != "none"
            or self.tenant_scope != "shared_public"
            or self.redaction != "none"
        ) and not self.policy_ref:
            raise ValueError(
                "non-public, PII, tenant-scoped, or redacted fields require policy_ref"
            )
        return self


def default_source_field_access_policies(
    fields: Sequence[FieldSpec],
    *,
    classification: Classification = "public",
    pii_tier: PIITier = "none",
    tenant_scope: TenantScope = "shared_public",
) -> tuple[SourceFieldAccessPolicy, ...]:
    """Build deterministic field policies for scaffolded SourceContract v2 rows."""

    field_ids = tuple(field.stable_id for field in fields) or ("*",)
    policy_ref = (
        "fabric.access.source_default"
        if classification != "public" or pii_tier != "none" or tenant_scope != "shared_public"
        else None
    )
    return tuple(
        SourceFieldAccessPolicy(
            field_id=field_id,
            decision_role="decision",
            classification=classification,
            pii_tier=pii_tier,
            tenant_scope=tenant_scope,
            redaction="none",
            policy_ref=policy_ref,
            reason=(
                f"{field_id} inherits SourceContract security classification {classification!r}."
            ),
        )
        for field_id in field_ids
    )


class SourceContractSecurity(BaseModel):
    """Security, access, and tenant-boundary contract."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pii_tier: PIITier = "none"
    classification: Classification = "public"
    tenant_scope: TenantScope = "shared_public"
    safe_filters_required: bool = True
    audit_required: bool = True
    field_policies: tuple[SourceFieldAccessPolicy, ...] = Field(default=())


class SourceContractQuality(BaseModel):
    """Declarative data-quality contract reference."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    contract_ref: str = Field(..., min_length=1, max_length=512)
    required_checks: tuple[str, ...] = Field(
        default=("schema_compliance", "finite_values", "bounded_reads")
    )
    min_quality_score: float = Field(default=0.8, ge=0.0, le=1.0)

    @field_validator("min_quality_score", mode="before")
    @classmethod
    def _validate_min_quality_score(cls, value: object) -> float:
        return ensure_unit_interval(value, what="min_quality_score")


class SourceContractSLA(BaseModel):
    """Source SLO/SLA declaration used by scorecards and release gates."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    refresh_frequency: str = Field(default="daily", min_length=1, max_length=64)
    max_latency: str = Field(default="PT2S", min_length=1, max_length=64)
    availability_target: float = Field(default=0.99, ge=0.0, le=1.0)
    freshness_slo_seconds: int = Field(default=86_400, ge=0)
    p95_latency_ms: float = Field(default=2_000.0, ge=0.0)
    replay_success_target: float = Field(default=0.99, ge=0.0, le=1.0)

    @classmethod
    def from_metadata(cls, metadata: ConnectorMetadataSpec) -> SourceContractSLA:
        sla = metadata.sla
        if sla is None:
            return cls()
        return cls(
            availability_target=sla.availability_target,
            freshness_slo_seconds=sla.freshness_slo_seconds,
            p95_latency_ms=sla.p95_latency_ms,
            replay_success_target=sla.replay_success_target,
        )


class SourceContractTerms(BaseModel):
    """Allowed/disallowed source use policy."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    allowed_uses: tuple[str, ...] = Field(default=("policy_analysis", "reporting"))
    disallowed_uses: tuple[str, ...] = Field(default=())
    terms_url: str | None = Field(default=None, max_length=2048)
    attribution_required: bool = False


class SourceContractReplay(BaseModel):
    """Replay fixture or explicit non-replayable reason."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    required: bool = True
    fixture_ref: str | None = Field(default=None, max_length=512)
    non_replayable_reason: str | None = Field(default=None, max_length=512)
    determinism_key: str | None = Field(default=None, max_length=256)

    @model_validator(mode="after")
    def _validate_replay_evidence(self) -> SourceContractReplay:
        if self.required and not self.fixture_ref:
            raise ValueError("replay.fixture_ref is required when replay.required=true")
        if not self.required and not self.non_replayable_reason:
            raise ValueError("replay.non_replayable_reason is required when replay.required=false")
        return self

    @property
    def has_replay_evidence(self) -> bool:
        return bool(self.fixture_ref or self.non_replayable_reason)


class SourceContractLineage(BaseModel):
    """Lineage seed required before a source becomes production-visible."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    seed_node_kind: str = Field(default="source_dataset", min_length=1, max_length=128)
    seed_fields: tuple[str, ...] = Field(default=())
    evidence_ref: str | None = Field(default=None, max_length=512)


class SourceContractTrust(BaseModel):
    """Source trust declaration and calibration state."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tier: SourceTrustTier = "unknown"
    calibration_status: CalibrationStatus = "heuristic"
    rationale: str = Field(default="", max_length=1024)


class SourceContractRetention(BaseModel):
    """Retention contract for source artifacts and replay evidence."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    policy: Literal["retain", "expire", "source_terms_bound"] = "retain"
    min_retention_days: int = Field(default=30, ge=0)
    artifact_retention_days: int = Field(default=365, ge=0)
    cold_storage_required: bool = False

    @model_validator(mode="after")
    def _validate_retention(self) -> SourceContractRetention:
        if self.artifact_retention_days < self.min_retention_days:
            raise ValueError("artifact_retention_days must be >= min_retention_days")
        return self


class SourceContractDocs(BaseModel):
    """Generated documentation targets for source platform reference."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    reference_page: str = "docs/reference/fabric/source-platform.md"
    generated_anchor: str | None = None


class SourceDeprecationPolicy(BaseModel):
    """Deprecation/sunset policy for source contracts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    deprecated_at: datetime | None = None
    sunset_at: datetime | None = None
    replacement_contract_id: str | None = Field(default=None, max_length=256)
    reason: str = Field(default="", max_length=1024)
    migration_note: str = Field(default="", max_length=1024)

    @field_validator("deprecated_at", "sunset_at", mode="after")
    @classmethod
    def _ensure_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class _SchemaMethod(Protocol):
    def __call__(self, by_alias: bool = ..., ref_template: str = ...) -> dict[str, Any]: ...


class _DualSchema:
    @overload
    def __get__(
        self, instance: None, owner: type[SourceContract] | None = None
    ) -> _SchemaMethod: ...

    @overload
    def __get__(
        self, instance: SourceContract, owner: type[SourceContract] | None = None
    ) -> SourceContractSchema: ...

    def __get__(
        self, instance: SourceContract | None, owner: type[SourceContract] | None = None
    ) -> _SchemaMethod | SourceContractSchema:
        if instance is not None:
            return instance.schema_contract
        if owner is None:
            raise RuntimeError("class owner is required for SourceContract schema access")
        return super(SourceContract, owner).schema


class SourceContract(BaseModel):
    """Best-in-class source contract covering schema, trust, quality, and replay."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        populate_by_name=True,
        ignored_types=(_DualSchema,),
    )

    # Preserve both public_stable surfaces under architecture/public_surface/contract.toml.
    # Mypy cannot model the instance field and inherited class method on one declaration.
    schema: ClassVar[_DualSchema] = _DualSchema()  # type: ignore[assignment]

    schema_version: str = SOURCE_CONTRACT_SCHEMA_VERSION
    id: str = Field(..., pattern=CONTRACT_ID_PATTERN)
    version: str = Field(..., pattern=r"^\d+\.\d+\.\d+$")
    owner: str = Field(..., min_length=1, max_length=128)
    reviewer: str = Field(..., min_length=1, max_length=128)
    source: SourceContractSource
    schema_contract: SourceContractSchema = Field(alias="schema")
    semantics: SourceContractSemantics
    security: SourceContractSecurity
    quality: SourceContractQuality
    sla: SourceContractSLA
    terms: SourceContractTerms
    replay: SourceContractReplay
    lineage: SourceContractLineage
    source_trust: SourceContractTrust
    processing: ProcessingGuaranteeContract = Field(default_factory=ProcessingGuaranteeContract)
    retention: SourceContractRetention = Field(default_factory=SourceContractRetention)
    docs: SourceContractDocs = Field(default_factory=SourceContractDocs)
    status: SourceStatus = "active"
    deprecation: SourceDeprecationPolicy | None = None
    created_at: datetime = Field(default_factory=_utc_now)

    @field_validator("created_at", mode="after")
    @classmethod
    def _ensure_created_at_utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def _validate_contract_evidence(self) -> SourceContract:
        if self.status == "active":
            if not self.schema_contract.has_schema_evidence:
                raise ValueError("active SourceContract requires schema evidence")
            if not self.quality.contract_ref:
                raise ValueError("active SourceContract requires quality contract ref")
            if not self.replay.has_replay_evidence:
                raise ValueError("active SourceContract requires replay evidence")
            if not self.lineage.seed_node_kind:
                raise ValueError("active SourceContract requires lineage seed")
            if not self.processing.idempotency.enabled:
                raise ValueError("active SourceContract requires idempotency policy")
            if (
                self.processing.idempotency.replay_retention_days
                < self.retention.min_retention_days
            ):
                raise ValueError("processing replay retention must cover minimum source retention")
            if (
                ProcessingGuarantee(self.processing.guarantee)
                == ProcessingGuarantee.EXACTLY_ONCE_NARROW
                and self.processing.atomicity_proof is None
            ):
                raise ValueError("exactly_once_narrow requires atomicity proof")
            self._validate_active_field_access_policies()
        if self.status in {"deprecated", "sunset"}:
            if self.deprecation is None:
                raise ValueError("deprecated/sunset SourceContract requires deprecation policy")
            if not self.deprecation.reason or not self.deprecation.migration_note:
                raise ValueError(
                    "deprecated/sunset SourceContract requires reason and migration_note"
                )
            if self.deprecation.sunset_at is None:
                raise ValueError("deprecated/sunset SourceContract requires a sunset_at date")
        return self

    def _validate_active_field_access_policies(self) -> None:
        policies = tuple(self.security.field_policies)
        if not policies:
            raise ValueError("active SourceContract requires field access policies")
        policy_ids = {policy.field_id for policy in policies}
        schema_field_ids = {field.stable_id for field in self.schema_contract.fields}
        if schema_field_ids:
            missing = sorted(schema_field_ids - policy_ids)
            if missing and "*" not in policy_ids:
                joined = ", ".join(missing[:8])
                raise ValueError(
                    f"active SourceContract missing field access policies for: {joined}"
                )
        elif "*" not in policy_ids:
            raise ValueError(
                "active SourceContract without concrete schema fields requires wildcard "
                "field access policy"
            )
        source_rank = _CLASSIFICATION_RANK[self.security.classification]
        max_field_rank = max(_CLASSIFICATION_RANK[policy.classification] for policy in policies)
        if max_field_rank > source_rank:
            raise ValueError("source-level classification must cover all field access policies")

    @property
    def content_hash(self) -> str:
        payload = self.model_dump(
            mode="json",
            by_alias=True,
            exclude={"created_at"},
        )
        digest = compute_content_hash(
            to_canonical_bytes(payload, spec=CanonSpec(forbid_floats=False))
        )
        return f"sha256:{digest}"

    @property
    def is_replayable(self) -> bool:
        return bool(self.replay.fixture_ref)

    @classmethod
    def from_connector_schema_contract(
        cls,
        schema_contract: ConnectorSchemaContract,
        *,
        metadata: ConnectorMetadataSpec | None = None,
        profile_id: str,
        owner: str | None = None,
        reviewer: str = "@fabric-reviewers",
        version: str = "1.1.0",
        domain: str = "general_policy_data",
        replay_fixture_ref: str | None = None,
        non_replayable_reason: str | None = None,
    ) -> SourceContract:
        """Create SourceContract v2 from the legacy ConnectorSchemaContract."""

        source_name = metadata.source_name if metadata is not None else ""
        source_org = metadata.source_organization if metadata is not None else ""
        source_url = metadata.source_url if metadata is not None else None
        quality_ref = (
            metadata.quality_contract_id
            if metadata is not None and metadata.quality_contract_id
            else f"fabric.quality.{schema_contract.contract_id}.v1"
        )
        classification = (
            _CLASSIFICATION_ADAPTER.validate_python(metadata.data_classification)
            if metadata is not None
            else "public"
        )
        field_policies = default_source_field_access_policies(
            schema_contract.schema.fields,
            classification=classification,
        )
        replay_required = replay_fixture_ref is not None
        # Mypy models the field name; preserve the established subclass-visible alias.
        return cls(  # type: ignore[call-arg]
            id=schema_contract.contract_id,
            version=version,
            owner=owner or (metadata.owner if metadata is not None else "@fabric-owners"),
            reviewer=reviewer,
            source=SourceContractSource(
                connector_id=schema_contract.connector_id,
                dataset_pattern=schema_contract.dataset_id,
                profile_id=profile_id,
                source_name=source_name,
                source_organization=source_org,
                source_url=source_url,
            ),
            schema=SourceContractSchema.from_connector_schema_contract(schema_contract),
            semantics=SourceContractSemantics(
                domain=domain,
                canonical_ids=(schema_contract.schema.schema_id,),
            ),
            security=SourceContractSecurity(
                classification=classification,
                field_policies=field_policies,
            ),
            quality=SourceContractQuality(
                contract_ref=quality_ref,
                required_checks=(
                    "schema_compliance",
                    "finite_values",
                    "freshness",
                    "safe_filters",
                    "bounded_reads",
                ),
            ),
            sla=SourceContractSLA.from_metadata(metadata)
            if metadata is not None
            else SourceContractSLA(),
            terms=SourceContractTerms(
                terms_url=source_url,
                attribution_required=bool(source_org),
            ),
            replay=SourceContractReplay(
                required=replay_required,
                fixture_ref=replay_fixture_ref,
                non_replayable_reason=(
                    None
                    if replay_required
                    else non_replayable_reason
                    or "Replay fixture has not been recorded for this migrated source yet."
                ),
                determinism_key=schema_contract.content_hash,
            ),
            lineage=SourceContractLineage(
                seed_node_kind="source_dataset",
                seed_fields=tuple(schema_contract.schema.field_names()[:8]),
                evidence_ref=schema_contract.content_hash,
            ),
            source_trust=SourceContractTrust(
                tier="institutional",
                calibration_status="heuristic",
                rationale="Migrated from ConnectorSchemaContract and connector metadata.",
            ),
            processing=default_processing_contract_for_connector(schema_contract.connector_id),
        )

    def to_snapshot_record(self) -> dict[str, Any]:
        """Serialize contract with stable evidence fields for snapshots."""

        payload = self.model_dump(mode="json", by_alias=True, exclude={"created_at"})
        return {
            "id": self.id,
            "version": self.version,
            "connector_id": self.source.connector_id,
            "profile_id": self.source.profile_id,
            "status": self.status,
            "content_hash": self.content_hash,
            "contract": payload,
        }

    def to_canonical_snapshot_record(
        self,
        *,
        hash_profile: Literal["fabric.source_contract.field_sets.v1"],
    ) -> dict[str, Any]:
        """Return an explicitly versioned snapshot with stable field-set order.

        The legacy hash and snapshot APIs retain their original wire identity.
        This profile sorts only declared FieldSpec set fields; it preserves all
        other snapshot fields and the existing created-at exclusion.
        """
        if hash_profile != SOURCE_CONTRACT_FIELD_SET_HASH_PROFILE:
            raise ValueError("source_contract_hash_profile_unsupported")
        record = self.to_snapshot_record()
        payload = record["contract"]
        for field in payload["schema"]["fields"]:
            for key in ("tags", "allowed_values"):
                if field[key] is not None:
                    field[key] = sorted(field[key])
        record["hash_profile"] = hash_profile
        digest = compute_content_hash(
            to_canonical_bytes(payload, spec=CanonSpec(forbid_floats=False))
        )
        record["content_hash"] = f"sha256:{digest}"
        return record


class SourceProgressContract(BaseModel):
    """Versioned event/progress extension over an unchanged SourceContract v2.

    This is an integrate contract, not an assertion of live source authority.
    Its finite-fixture reader derives the declared fixture's entire source set.
    Production sources need an independently admitted owner reader of their own;
    a provider's completeness flag, field name or inline contract is insufficient.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["fabric.source_progress.v1"] = "fabric.source_progress.v1"
    source_contract_id: str = Field(..., pattern=CONTRACT_ID_PATTERN)
    source_contract_version: str = Field(..., pattern=r"^\d+\.\d+\.\d+$")
    source_contract_content_hash: str = Field(..., pattern=r"^sha256:[a-f0-9]{64}$")
    schema_id: str = Field(..., min_length=1)
    schema_version_bound: str = Field(..., pattern=r"^\d+\.\d+(\.\d+)?$")
    schema_content_hash: str = Field(..., min_length=1)
    connector_id: str = Field(..., min_length=1)
    dataset_id: str = Field(..., min_length=1)
    event_fields: tuple[str, ...] = Field(..., min_length=1)
    version_fields: tuple[str, ...] = Field(..., min_length=1)
    transport_fields: tuple[str, ...] = Field(default=())
    version_strategy: Literal["etag", "revision", "timestamp"]
    uniqueness_scope: Literal["source_dataset_partition"] = "source_dataset_partition"
    dedupe_window_seconds: Literal[86400] = 86400
    admission_scope: Literal["finite_source_fixture"] = "finite_source_fixture"
    transport_kind: Literal["finite_history_file", "jsonl_file"] = "finite_history_file"
    transport_fixture_ref: str | None = None
    partition_key: str = Field(default="default", min_length=1)

    @model_validator(mode="after")
    def _validate_roles(self) -> SourceProgressContract:
        fields = self.event_fields + self.version_fields + self.transport_fields
        if any(not field.strip() for field in fields) or len(set(fields)) != len(fields):
            raise ValueError(
                "event, source-version and transport fields must be nonempty and disjoint"
            )
        if not self.partition_key.strip():
            raise ValueError("source progress partition must be nonempty")
        if self.transport_kind == "jsonl_file" and not self.transport_fixture_ref:
            raise ValueError("JSONL progress requires an owner-bound actual transport file")
        if self.transport_kind == "finite_history_file" and self.transport_fixture_ref is not None:
            raise ValueError("history replay uses the owner history file itself")
        return self

    def bind(self, source_contract: SourceContract) -> DataSchema:
        """Resolve the extension against the actual source owner and schema.

        The versioned envelope leaves all v2 fields and serialized identities
        unchanged. Missing/concrete-schema-free sources cannot enable dedupe.
        """
        import fnmatch

        schema = source_contract.schema_contract.to_data_schema()
        if (
            source_contract.status != "active"
            or source_contract.schema_version != SOURCE_CONTRACT_SCHEMA_VERSION
            or self.source_contract_id != source_contract.id
            or self.source_contract_version != source_contract.version
            or self.source_contract_content_hash != source_contract.content_hash
            or self.connector_id != source_contract.source.connector_id
            or not fnmatch.fnmatchcase(self.dataset_id, source_contract.source.dataset_pattern)
            or self.schema_id != schema.schema_id
            or self.schema_version_bound != str(schema.version)
            or self.schema_content_hash != schema.content_hash
        ):
            raise ValueError("source progress owner/schema identity differs")
        names = set(schema.field_names())
        if not set(self.event_fields + self.version_fields).issubset(names):
            raise ValueError("source progress roles are absent from the bound schema")
        if set(self.transport_fields) & names:
            raise ValueError("transport-only fields cannot be source data schema fields")
        key_types = {
            SchemaType.STRING,
            SchemaType.INT8,
            SchemaType.INT16,
            SchemaType.INT32,
            SchemaType.INT64,
            SchemaType.UINT8,
            SchemaType.UINT16,
            SchemaType.UINT32,
            SchemaType.UINT64,
        }
        if any(
            field.data_type not in key_types
            for field in schema.fields
            if field.name in self.event_fields + self.version_fields
        ):
            raise ValueError("source event/version roles require string or integer fields")
        if not source_contract.replay.fixture_ref:
            raise ValueError("finite source progress requires an owner-bound fixture")
        return schema

    @property
    def content_hash(self) -> str:
        """Return the exact extension identity, including role and scope semantics."""
        return "sha256:" + compute_content_hash(
            to_canonical_bytes(self.model_dump(mode="json"), spec=CanonSpec(forbid_floats=False))
        )


def source_contracts_snapshot_payload(
    contracts: Sequence[SourceContract],
    *,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Build deterministic SourceContract v2 snapshot payload."""

    return {
        "schema_version": SOURCE_CONTRACT_SCHEMA_VERSION,
        "generated_at": generated_at or _utc_now().isoformat(),
        "contracts": {
            contract.id: contract.to_snapshot_record()
            for contract in sorted(contracts, key=lambda item: item.id)
        },
    }


def source_contracts_compatibility_evidence(
    contracts: Sequence[SourceContract],
) -> dict[str, Any]:
    """Summarize SourceContract v2 migration state for the Fabric inventory."""

    rows = list(contracts)
    active = [contract for contract in rows if contract.status == "active"]
    replayable = [contract for contract in rows if contract.is_replayable]
    non_replayable_with_reason = [
        contract
        for contract in rows
        if not contract.is_replayable and contract.replay.non_replayable_reason
    ]
    field_policy_contracts = [contract for contract in active if contract.security.field_policies]
    field_policy_rows = [
        policy for contract in active for policy in contract.security.field_policies
    ]
    schema_field_policy_coverage = [
        contract for contract in active if _has_complete_field_policy_coverage(contract)
    ]
    return {
        "schema_version": SOURCE_CONTRACT_SCHEMA_VERSION,
        "contract_count": len(rows),
        "active_contract_count": len(active),
        "replay_fixture_count": len(replayable),
        "non_replayable_reason_count": len(non_replayable_with_reason),
        "field_access_policy_contract_count": len(field_policy_contracts),
        "field_access_policy_count": len(field_policy_rows),
        "schema_field_policy_coverage_count": len(schema_field_policy_coverage),
        "processing_guarantees": {
            contract.id: contract.processing.guarantee_value
            for contract in sorted(rows, key=lambda item: item.id)
        },
        "dedupe_window_seconds": {
            contract.id: contract.processing.idempotency.dedupe_window_seconds
            for contract in sorted(rows, key=lambda item: item.id)
        },
        "replay_retention_days": {
            contract.id: contract.processing.idempotency.replay_retention_days
            for contract in sorted(rows, key=lambda item: item.id)
        },
        "contracts": [contract.id for contract in sorted(rows, key=lambda item: item.id)],
    }


def _has_complete_field_policy_coverage(contract: SourceContract) -> bool:
    policies = {policy.field_id for policy in contract.security.field_policies}
    if not policies:
        return False
    schema_field_ids = {field.stable_id for field in contract.schema.fields}
    if "*" in policies:
        return True
    if not schema_field_ids:
        return False
    return schema_field_ids.issubset(policies)


def load_source_contracts(payload: Mapping[str, Any]) -> tuple[SourceContract, ...]:
    """Parse SourceContract v2 snapshot payload or a raw mapping of contracts."""

    raw_contracts = payload.get("contracts", payload)
    if not isinstance(raw_contracts, Mapping):
        raise TypeError("SourceContract payload must contain a contracts mapping")
    contracts: list[SourceContract] = []
    for raw_value in raw_contracts.values():
        if isinstance(raw_value, Mapping) and "contract" in raw_value:
            raw_value = raw_value["contract"]
        contracts.append(SourceContract.model_validate(raw_value))
    return tuple(sorted(contracts, key=lambda item: item.id))
