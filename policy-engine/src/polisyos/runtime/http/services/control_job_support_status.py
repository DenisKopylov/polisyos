"""Minimal Runtime job-status projection for an explicitly granted service principal."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core.contracts.control import ControlJobState
from polisyos.core.contracts.runtime import ApiMeta

if TYPE_CHECKING:
    from polisyos.runtime.http.services.control_plane_store import ControlJobRecord


class ControlJobSupportStatusResponse(BaseModel):
    """Expose the job identifier, current attempt count, and lifecycle status only."""

    model_config = ConfigDict(extra="forbid")

    meta: ApiMeta
    job_id: str
    state: ControlJobState
    attempt: int = Field(ge=0, strict=True)
    submitted_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None


def project_control_job_support_status(
    record: ControlJobRecord,
    *,
    request_id: str | None,
) -> ControlJobSupportStatusResponse:
    """Project a verified durable job row without loading progress or diagnostic readers."""
    return ControlJobSupportStatusResponse(
        meta=ApiMeta(request_id=request_id or "control-job-support-status"),
        job_id=record.job_id,
        state=record.state,
        attempt=record.attempt,
        submitted_at=record.created_at,
        started_at=record.started_at,
        finished_at=record.finished_at,
    )
