"""Typed durable receipt for an LLM provider dispatch that did not settle normally."""

from __future__ import annotations

from datetime import UTC, datetime
from math import isfinite
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.llm import LLMSettlementOwnershipError

LLM_DISPATCH_SETTLEMENT_KEY = "llm_dispatch_settlement"
LLM_DISPATCH_SETTLEMENT_SCHEMA = "polisyos.runtime.llm_dispatch_settlement.v1"


class ControlJobLLMDispatchSettlementReceipt(BaseModel):
    """Record a pre-POST refusal or ambiguous provider outcome for one job attempt."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["polisyos.runtime.llm_dispatch_settlement.v1"] = (
        LLM_DISPATCH_SETTLEMENT_SCHEMA
    )
    status: Literal["refused", "outcome_unknown"]
    reason_code: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_:-]+$")
    provider_post: Literal["not_started", "outcome_unknown"]
    automatic_replay: Literal["prohibited"] = "prohibited"
    retry_after_s: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    job_attempt: int = Field(ge=1)
    worker_id: str = Field(min_length=1)
    recorded_at: str = Field(min_length=1)

    @model_validator(mode="after")
    def _match_dispatch_state(self) -> ControlJobLLMDispatchSettlementReceipt:
        """Keep the POST boundary and retry claim consistent with the status."""
        if self.status == "refused":
            if self.provider_post != "not_started":
                raise ValueError("control_job_llm_dispatch_receipt_post_state_mismatch")
        elif self.provider_post != "outcome_unknown" or self.retry_after_s is not None:
            raise ValueError("control_job_llm_dispatch_receipt_post_state_mismatch")
        return self

    @property
    def error_message(self) -> str:
        """Return the bounded stable failure code persisted on the control job."""
        return f"llm_dispatch_{self.status}:{self.reason_code}"

    def to_progress(self) -> dict[str, object]:
        """Return the JSON-safe receipt stored under the job progress details."""
        return self.model_dump(mode="json")


def llm_dispatch_settlement_from_error(
    exc: Exception,
    *,
    job_attempt: int,
    worker_id: str | None,
) -> ControlJobLLMDispatchSettlementReceipt | None:
    """Build a receipt only for typed pre-POST refusal or unknown POST outcome."""
    if not isinstance(exc, LLMSettlementOwnershipError):
        return None
    reason = getattr(exc, "reason", None)
    if (
        type(reason) is not str
        or not reason
        or len(reason) > 128
        or not all(
            character.isascii() and (character.isalnum() or character in "_:-")
            for character in reason
        )
        or type(job_attempt) is not int
        or job_attempt < 1
        or type(worker_id) is not str
        or not worker_id
    ):
        return None
    status_value = getattr(exc, "status", None)
    if status_value == "unrun":
        status: Literal["refused", "outcome_unknown"] = "refused"
        provider_post: Literal["not_started", "outcome_unknown"] = "not_started"
        raw_retry_after = getattr(exc, "retry_after_s", None)
        retry_after_s = (
            float(raw_retry_after)
            if type(raw_retry_after) in (int, float)
            and isfinite(raw_retry_after)
            and raw_retry_after >= 0
            else None
        )
    elif status_value == "unknown":
        status = "outcome_unknown"
        provider_post = "outcome_unknown"
        retry_after_s = None
    else:
        return None
    return ControlJobLLMDispatchSettlementReceipt(
        status=status,
        reason_code=reason,
        provider_post=provider_post,
        retry_after_s=retry_after_s,
        job_attempt=job_attempt,
        worker_id=worker_id,
        recorded_at=datetime.now(UTC).isoformat(timespec="microseconds"),
    )


def llm_dispatch_settlement_from_progress(
    progress: object,
) -> ControlJobLLMDispatchSettlementReceipt | None:
    """Validate and read the durable dispatch receipt from one job progress object."""
    if not isinstance(progress, dict):
        return None
    details = progress.get("details")
    if not isinstance(details, dict):
        return None
    raw_receipt = details.get(LLM_DISPATCH_SETTLEMENT_KEY)
    if raw_receipt is None:
        return None
    try:
        return ControlJobLLMDispatchSettlementReceipt.model_validate(raw_receipt, strict=True)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("control_job_llm_dispatch_settlement_receipt_malformed") from exc
