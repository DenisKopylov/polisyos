"""Content-addressed results of offline migration, with no publication authority."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .owned_attempt_anchor import SelectedArtifactRef

MIGRATION_RECEIPT_KIND = "runtime.migration_receipt"
MIGRATION_RECEIPT_SCHEMA = "polisyos.runtime.MigrationReceipt"

type _Text = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]
type _Component = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9.-]*==[^=\s]+$")]
type _Digest = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]


class _Strict(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, revalidate_instances="always"
    )


class MigrationMaterial(_Strict):
    """Pin both raw bytes and a single versioned view of those bytes."""

    ref: SelectedArtifactRef
    schema_name: _Text
    schema_version: _Text
    payload_sha256: _Digest

    @model_validator(mode="after")
    def _same_contents(self) -> Self:
        if self.payload_sha256 != self.ref.artifact_id.root:
            raise ValueError("migration payload digest differs from its CAS reference")
        return self


class MigrationRule(_Strict):
    """Identify the registered transformation, separately from the wire schema."""

    family: _Text
    owner: _Text
    converter: _Text
    version: _Text
    source_version: _Text
    target_version: _Text


class MigrationEnvironment(_Strict):
    """Record the offline interpreter, lock and actual components of the selected route."""

    profile: Literal["migrations", "local_rehearsal"]
    project_sha256: _Digest
    python: _Text
    platform: _Text
    deps_lock_hash: _Digest
    components: Annotated[tuple[_Component, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _canonical_components(self) -> Self:
        names = [component.partition("==")[0] for component in self.components]
        if len(names) != len(set(names)) or tuple(sorted(self.components)) != self.components:
            raise ValueError("migration components must be sorted and distinct")
        return self


class MigrationStatus(_Strict):
    """Retain one source observation at its original location, without composing verdicts."""

    location: _Text
    status: Literal[
        "current",
        "active",
        "stale",
        "partial",
        "contested",
        "revoked",
        "reissued",
        "superseded",
        "withdrawn",
        "warning",
        "review_required",
        "requires_human_review",
        "blocked",
        "limited",
        "admissible",
        "publishable",
    ]


class MigrationSuccess(_Strict):
    """Represent a completed conversion only."""

    outcome: Literal["converted"]
    target: MigrationMaterial


class MigrationRefusal(_Strict):
    """Preserve a blocked or failed attempt without an apparent target."""

    outcome: Literal["blocked", "error"]
    reason: _Text


class MigrationReceipt(_Strict):
    """Record a single migration event. Its selected CAS reference is its external ID."""

    schema_version: Literal["1.0"]
    source: MigrationMaterial
    rule: MigrationRule
    environment: MigrationEnvironment
    actor: _Text
    origin: _Text
    tenant_id: _Text
    cell_id: _Text | None = None
    audience: Literal["migration_auditor"]
    purpose: Literal["migration_verification"]
    may_not_use_for: tuple[
        Literal["source_admission"], Literal["publication"], Literal["execution"]
    ]
    event_time: AwareDatetime
    record_time: AwareDatetime
    source_statuses: tuple[MigrationStatus, ...]
    result: Annotated[MigrationSuccess | MigrationRefusal, Field(discriminator="outcome")]

    @model_validator(mode="after")
    def _check_consistency(self) -> Self:
        if self.record_time < self.event_time:
            raise ValueError("migration record precedes event")
        if self.source.schema_version != self.rule.source_version:
            raise ValueError("migration source version mismatch")
        if (
            isinstance(self.result, MigrationSuccess)
            and self.result.target.schema_version != self.rule.target_version
        ):
            raise ValueError("migration target version mismatch")
        locations = [item.location for item in self.source_statuses]
        if len(set(locations)) != len(locations):
            raise ValueError("ambiguous migration status location")
        return self
