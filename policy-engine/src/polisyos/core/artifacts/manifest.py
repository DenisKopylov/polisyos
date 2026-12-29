"""Define CAS manifest/reference models that encode artifact lineage and ABI hints.

`ArtifactManifest` is the durable sidecar contract stored next to each blob in
`FileSystemCAS`. `ArtifactRef`/`InputRef` form the lineage boundary consumed by
runtime APIs, registry bundles, and governance reports.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    field_serializer,
    field_validator,
    model_validator,
)

from ..components.ids import ComponentId
from .ids import ArtifactID


def utc_now() -> datetime:
    """Return a UTC timestamp rounded to whole seconds for manifest defaults."""
    return datetime.now(UTC).replace(microsecond=0)


class SchemaInfo(BaseModel):
    """Identify the schema contract that describes an artifact payload."""

    model_config = ConfigDict(extra="forbid")
    name: str
    version: str


class CanonInfo(BaseModel):
    """Record the canonicalization rules used before hashing/storing JSON payloads."""

    model_config = ConfigDict(extra="forbid")
    name: str = "polisyos.canon.json"
    version: str = "0.2.0"
    forbid_floats: bool = True
    forbid_nan_inf: bool = True
    exclude_none: bool = True
    max_depth: int = 128
    sort_keys: bool = True
    separators: tuple[str, str] = (",", ":")
    ensure_ascii: bool = False

    @classmethod
    def from_spec(cls, spec: Any) -> CanonInfo:
        """Build manifest canon metadata from a duck-typed canonicalization spec."""
        return cls(
            name=getattr(spec, "name", cls.model_fields["name"].default),
            version=getattr(spec, "version", cls.model_fields["version"].default),
            forbid_floats=getattr(spec, "forbid_floats", cls.model_fields["forbid_floats"].default),
            forbid_nan_inf=getattr(
                spec, "forbid_nan_inf", cls.model_fields["forbid_nan_inf"].default
            ),
            exclude_none=getattr(spec, "exclude_none", cls.model_fields["exclude_none"].default),
            max_depth=getattr(spec, "max_depth", cls.model_fields["max_depth"].default),
            sort_keys=getattr(spec, "sort_keys", cls.model_fields["sort_keys"].default),
            separators=getattr(spec, "separators", cls.model_fields["separators"].default),
            ensure_ascii=getattr(spec, "ensure_ascii", cls.model_fields["ensure_ascii"].default),
        )


def _canon_info_for_spec(
    spec: Any,
    supplied: CanonInfo | None,
    *,
    violation_type: type[ValueError],
) -> CanonInfo:
    """Require persisted canonical metadata to match the encoder settings."""
    expected = CanonInfo.from_spec(spec)
    if supplied is not None and supplied != expected:
        raise violation_type(
            "canon metadata must match the canonicalization spec used for encoding"
        )
    return expected


class GitInfo(BaseModel):
    """Capture producer git provenance attached to a manifest."""

    model_config = ConfigDict(extra="forbid")
    commit: str
    dirty: bool = False


class ProducerInfo(BaseModel):
    """Identify the component/version that produced an artifact."""

    model_config = ConfigDict(extra="forbid")
    component: ComponentId | str
    version: str
    git: GitInfo | None = None

    @field_validator("component")
    @classmethod
    def _coerce_component_id(cls, value: ComponentId | str) -> ComponentId | str:
        """Preserve invalid legacy strings but coerce valid component IDs."""
        if isinstance(value, ComponentId):
            return value
        if isinstance(value, str):
            try:
                return ComponentId.parse(value)
            except Exception:
                return value
        raise TypeError("component must be ComponentId or str")


class EnvInfo(BaseModel):
    """Summarize the runtime environment fingerprint persisted with a manifest."""

    model_config = ConfigDict(extra="forbid")
    python: str
    platform: str
    deps_lock_hash: str


class WarningRecord(BaseModel):
    """Attach non-fatal producer/runtime warnings to an artifact manifest."""

    model_config = ConfigDict(extra="forbid")
    code: str
    msg: str
    data: dict[str, Any] | None = None


class ArtifactRetentionPolicyInfo(BaseModel):
    """Persist retention policy metadata resolved at write time."""

    model_config = ConfigDict(extra="forbid")

    scope: str
    retention_days: int = Field(ge=0)
    delete_on_expiry: bool = True


class ArtifactEncryptionPolicyInfo(BaseModel):
    """Persist at-rest encryption requirements and verification status."""

    model_config = ConfigDict(extra="forbid")

    mode: str = "none"
    enforced: bool = False
    verified: bool = False
    key_reference: str | None = None


class ArtifactGovernanceInfo(BaseModel):
    """Persist governance metadata propagated into stored artifacts."""

    model_config = ConfigDict(extra="forbid")

    classification: str = "public"
    column_classification: dict[str, str] = Field(default_factory=dict)
    retention: ArtifactRetentionPolicyInfo | None = None
    encryption: ArtifactEncryptionPolicyInfo | None = None


class IntegrityInfo(BaseModel):
    """Persist the expected payload digest and optional extra integrity metadata."""

    model_config = ConfigDict(extra="forbid")
    sha256: str
    optional: dict[str, str] | None = None


class ArtifactTenantContextInfo(BaseModel):
    """Persist the tenant/cell context that owned an authority-bearing write."""

    model_config = ConfigDict(extra="forbid")

    tenant_id: str
    cell_id: str | None = None


class ArtifactSameInputClosureInfo(BaseModel):
    """Summarize the same-input closure identity carried by runtime authority."""

    model_config = ConfigDict(extra="forbid")

    closure_id: str
    status: str
    closure_sha256: str | None = None
    run_id: str
    job_id: str
    tenant_id: str
    cell_id: str | None = None
    evidence_input_refs: tuple[str, ...] = Field(default=())


class ArtifactAuthorityInfo(BaseModel):
    """Link a CAS artifact manifest to its runtime authority records."""

    model_config = ConfigDict(extra="forbid")

    authority_envelope_ref: str
    authority_envelope_manifest_profile_sha256: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    diagnostic_event_ref: str
    diagnostic_event_manifest_profile_sha256: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    manifest_ref: str
    payload_sha256: str


class InputRef(BaseModel):
    """Declare one upstream artifact edge in a manifest lineage DAG."""

    model_config = ConfigDict(extra="forbid")
    artifact_id: ArtifactID
    role: str
    manifest_profile_sha256: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )

    @field_serializer("artifact_id")
    def _serialize_artifact_id(self, value: object) -> str:
        return _artifact_id_wire_text(value)

    @field_validator("manifest_profile_sha256")
    @classmethod
    def _validate_manifest_profile_sha256(cls, value: str | None) -> str | None:
        if value is not None and not _is_manifest_profile_sha256(value):
            raise ValueError("manifest_profile_sha256 must be sha256:<64 lowercase hex>")
        return value


def _coerce_input_ref(value: object) -> InputRef:
    """Normalize supported lineage inputs to the manifest's typed owner."""
    if isinstance(value, InputRef):
        return value
    if isinstance(value, dict):
        return InputRef.model_validate(value)
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return InputRef.model_validate(model_dump(mode="python"))
    return InputRef.model_validate(
        {
            "artifact_id": getattr(value, "artifact_id", None),
            "role": getattr(value, "role", None),
            "manifest_profile_sha256": getattr(value, "manifest_profile_sha256", None),
        }
    )


class ArtifactRef(BaseModel):
    """Reference an artifact across service, registry, and governance boundaries."""

    model_config = ConfigDict(extra="forbid")
    artifact_id: ArtifactID
    kind: str
    media_type: str
    manifest_profile_sha256: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )

    @field_serializer("artifact_id")
    def _serialize_artifact_id(self, value: object) -> str:
        return _artifact_id_wire_text(value)

    @field_validator("manifest_profile_sha256")
    @classmethod
    def _validate_manifest_profile_sha256(cls, value: str | None) -> str | None:
        if value is not None and not _is_manifest_profile_sha256(value):
            raise ValueError("manifest_profile_sha256 must be sha256:<64 lowercase hex>")
        return value


def input_ref_from_artifact_ref(ref: ArtifactRef, *, role: str) -> InputRef:
    """Build one lineage edge while preserving the exact selected manifest view.

    Args:
        ref: Artifact reference whose selected manifest profile must remain bound.
        role: Lineage role assigned to this upstream artifact.

    Returns:
        InputRef: The artifact identity, role, and selected profile as one edge.
    """
    return InputRef(
        artifact_id=ref.artifact_id,
        role=role,
        manifest_profile_sha256=ref.manifest_profile_sha256,
    )


def artifact_ref_identity_key(ref: ArtifactRef) -> tuple[str, str, str, str | None]:
    """Return the complete identity used to distinguish artifact views.

    Args:
        ref: Typed artifact reference to compare with another view.

    Returns:
        tuple[str, str, str, str | None]: Artifact ID, kind, media type, profile.
    """
    return (
        str(ref.artifact_id),
        ref.kind,
        ref.media_type,
        ref.manifest_profile_sha256,
    )


class ArtifactManifest(BaseModel):
    """Describe one CAS object, its ABI hints, and its direct lineage inputs.

    The manifest is immutable once written next to the content-addressed blob.
    `artifact_id` must match the blob bytes, and `inputs` encodes direct
    upstream dependencies used by lineage reconstruction.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    manifest_schema_version: Literal["v1", "v2", "v3"] = Field(
        default="v1", exclude_if=lambda value: value == "v1"
    )
    artifact_id: ArtifactID
    kind: str
    media_type: str

    byte_size: int = Field(ge=0)
    created_at: datetime = Field(default_factory=utc_now)

    artifact_schema: SchemaInfo | None = Field(default=None, alias="schema")
    canon: CanonInfo | None = None

    inputs: list[InputRef] = Field(default_factory=list)

    producer: ProducerInfo | None = None
    env: EnvInfo | None = None
    governance: ArtifactGovernanceInfo | None = None
    tenant_context: ArtifactTenantContextInfo | None = None
    same_input_closure: ArtifactSameInputClosureInfo | None = None
    authority: ArtifactAuthorityInfo | None = None

    integrity: IntegrityInfo
    warnings: list[WarningRecord] = Field(default_factory=list)

    @field_serializer("artifact_id")
    def _serialize_artifact_id(self, value: object) -> str:
        return _artifact_id_wire_text(value)

    @model_validator(mode="after")
    def _require_versioned_schema_for_selected_input_views(self) -> ArtifactManifest:
        """Require a versioned schema marker for selected-input hash bytes."""
        if self.manifest_schema_version == "v1" and any(
            input_ref.manifest_profile_sha256 is not None for input_ref in self.inputs
        ):
            raise ValueError(
                "manifest_schema_version v2 or later is required for selected input manifest views"
            )
        return self


def _is_manifest_profile_sha256(value: str) -> bool:
    return (
        len(value) == 71
        and value.startswith("sha256:")
        and all(character in "0123456789abcdef" for character in value[7:])
    )


def _native_model_fields(value: object) -> dict[str, Any]:
    """Snapshot stored selector fields without consulting callback-bearing storage."""
    storage = BaseModel.__dict__["__dict__"].__get__(value)
    entries = tuple(storage.items()) if type(storage) is dict else None
    if entries is None or any(type(name) is not str for name, _ in entries):
        raise TypeError("artifact selector requires native model fields with string keys")
    return dict(entries)


def _artifact_id_wire_text(value: object) -> str:
    """Project an ID wrapper to validated wire text without changing CAS selector types."""
    if type.__subclasscheck__(RootModel, type(value)):
        # A constructed reference may retain the IR layer's own root model.
        # Do not delegate the wire identity to its display or dump callbacks.
        value = _native_model_fields(value).get("root")
    return _revalidate_artifact_id(value).root


def _revalidate_artifact_id(value: object) -> ArtifactID:
    """Validate an artifact ID from its raw root, including existing instances."""
    raw_value = value
    if type.__subclasscheck__(ArtifactID, type(value)):
        raw_value = _native_model_fields(value).get("root")
    if not type.__subclasscheck__(str, type(raw_value)):
        raw_value = None
    # The validated value is the original string subclass or None. The cast
    # satisfies RootModel[str]'s constructor annotation without coercing None.
    return ArtifactID(cast("Any", raw_value))


def artifact_reference_parts(
    value: ArtifactID | ArtifactRef | str,
) -> tuple[ArtifactID, str | None, ArtifactRef | None]:
    """Normalize a CAS identity while retaining any exact manifest selector."""
    if type.__subclasscheck__(ArtifactRef, type(value)):
        # model_dump invokes the ID serializer before it can revalidate a
        # model_copy-mutated nested ID. Validate its raw root and build the ref
        # from raw model fields so malformed state never reaches CAS I/O.
        fields = _native_model_fields(value)
        fields["artifact_id"] = _revalidate_artifact_id(fields.get("artifact_id"))
        ref = cast("type[ArtifactRef]", type(value)).model_validate(fields)
        return ref.artifact_id, ref.manifest_profile_sha256, ref
    if type.__subclasscheck__(ArtifactID, type(value)):
        return _revalidate_artifact_id(value), None, None
    if type.__subclasscheck__(str, type(value)):
        return _revalidate_artifact_id(value), None, None
    return cast("ArtifactID", value), None, None
