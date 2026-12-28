"""Typed restart bindings for a fully verified CAS default inventory."""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

_HEX = r"^[0-9a-f]{64}$"


class _InventorySnapshotAnchor(BaseModel):
    """Bind a verified inventory cut to its owner scope and filesystem source.

    The anchor records a recomputed snapshot, not authority to publish a
    consumer's output. Consumers must retain it with their own durable state.
    The capture time is an unverified local timestamp, carried from the
    consumer's anchor on resume, and is not an independent time attestation.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["policyos.cas.verified-inventory-snapshot.v1"] = (
        "policyos.cas.verified-inventory-snapshot.v1"
    )
    store_path: str = Field(min_length=1)
    store_device: int = Field(ge=0)
    store_inode: int = Field(ge=0)
    tenant_id: str | None
    cell_id: str | None
    scratch_base: str = Field(min_length=1)
    scratch_slot_sha256: str = Field(pattern=_HEX)
    captured_at: datetime
    captured_at_provenance: Literal["consumer_asserted"] = "consumer_asserted"
    namespace_count: int = Field(ge=0)
    namespace_sha256: str = Field(pattern=_HEX)
    views_count: int = Field(ge=0)
    views_sha256: str = Field(pattern=_HEX)
    owner_generation: str = Field(min_length=1)
    default_count: int = Field(ge=0)
    default_sha256: str = Field(pattern=_HEX)

    @model_validator(mode="after")
    def _validate_scope_and_time(self) -> Self:
        if not self.store_path.startswith("/") or self.captured_at.utcoffset() is None:
            raise ValueError("inventory snapshot path or time is not established")
        if self.cell_id is not None and self.tenant_id is None:
            raise ValueError("inventory snapshot cell requires tenant")
        if not self.scratch_base.startswith("/"):
            raise ValueError("inventory scratch base is not absolute")
        return self

    def digest(self) -> str:
        """Return a stable identity for the complete bound snapshot."""
        return hashlib.sha256(self.model_dump_json().encode("utf-8")).hexdigest()


class _InventoryCursorPosition(BaseModel):
    """Identify an acknowledged prefix without asserting its consumer effects."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["policyos.cas.verified-inventory-position.v1"] = (
        "policyos.cas.verified-inventory-position.v1"
    )
    snapshot_sha256: str = Field(pattern=_HEX)
    processed_count: int = Field(ge=1)
    last_artifact_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    prefix_sha256: str = Field(pattern=_HEX)
    completion_provenance: Literal["consumer_asserted"] = "consumer_asserted"
