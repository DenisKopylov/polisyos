"""Cursor and checkpoint contracts for incremental and streaming ingestion."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from polisyos.core.artifacts.manifest import ArtifactRef


class WatermarkType(str, Enum):
    """Watermark strategy used for cursor tracking."""

    TIMESTAMP = "timestamp"
    ETAG = "etag"
    REVISION = "revision"
    OFFSET = "offset"
    SCHEMA = "schema"


class StreamLifecycleState(str, Enum):
    """Lifecycle state for a resumable stream subscription."""

    ACTIVE = "active"
    PAUSED = "paused"
    CLOSED = "closed"


class WindowStrategy(str, Enum):
    """Logical windowing strategy for event-driven ingestion."""

    TUMBLING = "tumbling"
    SLIDING = "sliding"
    SESSION = "session"
    COUNT = "count"


class CursorState(BaseModel):
    """Persisted cursor for incremental ingestion."""

    model_config = ConfigDict(extra="forbid")

    cursor_id: str = Field(
        description=(
            "Unique identifier: '{connector_id}:{dataset_id}' for the default partition; "
            "'{connector_id}:{dataset_id}:{partition_key}' for a non-default stream partition"
        ),
    )
    connector_id: str
    dataset_id: str
    watermark_type: WatermarkType
    watermark_value: str = Field(
        description="The actual cursor value (timestamp ISO, ETag, revision, offset)",
    )
    created_at: datetime
    ingestion_run_id: str | None = None
    evidence_bundle_ref: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class IncrementalCheckpoint(BaseModel):
    """Checkpoint for mid-ingestion recovery."""

    model_config = ConfigDict(extra="forbid")

    checkpoint_id: str
    connector_id: str
    datasets_completed: list[str] = Field(default_factory=list)
    datasets_pending: list[str] = Field(default_factory=list)
    cursor_states: list[CursorState] = Field(default_factory=list)
    stream_checkpoints: list[StreamCheckpoint] = Field(default_factory=list)
    created_at: datetime


class StreamCheckpoint(BaseModel):
    """Checkpoint for one stream partition/offset pair."""

    model_config = ConfigDict(extra="forbid")

    checkpoint_id: str
    stream_id: str = Field(
        description="Unique stream identifier: '{connector_id}:{dataset_id}:{partition_key}'",
    )
    connector_id: str
    dataset_id: str
    partition_key: str = Field(default="default")
    offset: int = Field(default=0, ge=0)
    resume_token: str | None = None
    watermark_type: WatermarkType = WatermarkType.OFFSET
    lifecycle_state: StreamLifecycleState = StreamLifecycleState.ACTIVE
    dedupe_keys: tuple[str, ...] = Field(default_factory=tuple)
    schema_fingerprint: str | None = None
    created_at: datetime
    committed_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class PartitionCursorState(BaseModel):
    """Persisted state for one independently resumable ingestion partition."""

    model_config = ConfigDict(extra="forbid")

    plan_id: str
    partition_id: str
    connector_id: str
    dataset_id: str
    partition_key: str
    partition_bounds: dict[str, Any] = Field(default_factory=dict)
    source_cursor: str | None = None
    expected_cardinality: int | None = None
    merge_policy: str = "append"
    status: str = "pending"
    last_error: str | None = None
    checkpoint_id: str | None = None
    updated_at: datetime
    metadata: dict[str, Any] = Field(default_factory=dict)


class PartitionAttemptFence(BaseModel):
    """Reservation for one bounded partition cut against its expected prior commit."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    attempt_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    plan_id: str
    partition_id: str
    connector_id: str
    dataset_id: str
    partition_key: str
    tenant_id: str | None = None
    cell_id: str | None = None
    actor_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    capture_scope_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    expected_prior_ref: ArtifactRef | None = None


class PartitionSourceProgress(BaseModel):
    """Verified local source cut with its independently counted rows."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    plan_id: str
    partition_id: str
    connector_id: str
    dataset_id: str
    partition_key: str
    source_cursor: str = Field(min_length=1)
    cardinality: int = Field(ge=0)
    recorded_at: AwareDatetime


class PartitionCommitReceipt(BaseModel):
    """Committed local partition cut with exact CAP, progress and predecessor lineage."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["fabric.partition_commit_receipt.v1"] = (
        "fabric.partition_commit_receipt.v1"
    )
    attempt: PartitionAttemptFence
    progress_ref: ArtifactRef
    capture_ref: ArtifactRef
    committed_at: AwareDatetime | None = Field(
        default=None,
        description="Native owner time when the conditional commit receipt was issued",
    )


__all__ = [
    "CursorState",
    "IncrementalCheckpoint",
    "PartitionAttemptFence",
    "PartitionCommitReceipt",
    "PartitionCursorState",
    "PartitionSourceProgress",
    "StreamCheckpoint",
    "StreamLifecycleState",
    "WatermarkType",
    "WindowStrategy",
]
