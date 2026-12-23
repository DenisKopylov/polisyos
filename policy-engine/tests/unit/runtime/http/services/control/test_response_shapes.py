from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

from polisyos.core.contracts.control import ControlApprovalProjection, ControlProjectionSource
from polisyos.runtime.http.services.control.response_shapes import (
    _approval_projection,
    _project_call_event_cost,
)


def test_call_event_projection_preserves_high_precision_decimal_amount_as_text() -> None:
    amount = Decimal("9007199254740993.000000001")

    projected = _project_call_event_cost(
        {
            "event_id": "fixture-call",
            "cost_origin": "reported",
            "amount": amount,
            "settlement_status": "committed",
            "durability": "ledger",
        }
    )

    assert projected["amount"] == str(amount)
    assert isinstance(projected["amount"], str)
    assert Decimal(projected["amount"]) == amount


def _approval_projection_for_status(
    quality_status: str | None,
    *,
    runtime_state: str,
) -> ControlApprovalProjection:
    return _approval_projection(
        progress={
            "approval_projection": {"eligible": True, "state": "approval_ready"},
            "quality_scorecard": {
                "approval_eligibility": {"eligible": True, "state": "approval_ready"}
            },
        },
        record=SimpleNamespace(
            effective_execution_profile="production",
            state=runtime_state,
        ),
        quality_status=quality_status,
        authority_gaps=[],
        projection_source=ControlProjectionSource(
            source_surface="runtime.control_job",
            source_detail="control_store_progress",
            authority_level="projection_only",
            projection_policy="projection_only",
        ),
    )


def test_completed_serious_projection_requires_known_quality_status() -> None:
    unknown = _approval_projection_for_status("future_quality_status", runtime_state="completed")
    assert unknown.eligible is False
    assert unknown.state == "quality_status_unrecognized"
    assert "quality_status_unrecognized" in unknown.reasons

    missing = _approval_projection_for_status(None, runtime_state="completed")
    assert missing.eligible is False
    assert missing.state == "quality_status_missing"
    assert "quality_status_missing" in missing.reasons

    pending = _approval_projection_for_status(None, runtime_state="pending")
    assert pending.eligible is True
    assert pending.state == "approval_ready"

    passing = _approval_projection_for_status("pass", runtime_state="completed")
    assert passing.eligible is True
    assert passing.state == "approval_ready"
