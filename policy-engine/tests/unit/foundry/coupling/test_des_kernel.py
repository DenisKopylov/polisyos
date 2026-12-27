from __future__ import annotations

import jax
import numpy as np
import pytest

from polisyos.foundry.contracts.state import QueueRuntimeState
from polisyos.foundry.coupling.des_kernel import (
    STATUS_COMPLETED,
    STATUS_IN_SERVICE,
    STATUS_NONE,
    STATUS_QUEUED,
    STATUS_REJECTED,
    QueueDESKernel,
)
from polisyos.foundry.coupling.messages import (
    KIND_CLAIM_ARRIVAL,
    KIND_ELIGIBILITY_UPDATE,
    KIND_QUEUE_REJECT,
    KIND_SERVICE_COMPLETE,
    KIND_SERVICE_START,
    SOURCE_ABM,
    TARGET_ABM,
    TARGET_DES,
    CouplingMessage,
)


def _claim(slot: int, priority: int) -> CouplingMessage:
    return CouplingMessage(
        time=0.0,
        source=SOURCE_ABM,
        target=TARGET_DES,
        kind=KIND_CLAIM_ARRIVAL,
        entity_id=f"agent-{slot}",
        priority=priority,
    )


def _release(
    entity_id: int | str | None,
    *,
    eligible: bool = True,
    time: float = 0.0,
    source: str = SOURCE_ABM,
    target: str = TARGET_DES,
    priority: int = 0,
    payload: dict[str, object] | None = None,
) -> CouplingMessage:
    return CouplingMessage(
        time=time,
        source=source,
        target=target,
        kind=KIND_ELIGIBILITY_UPDATE,
        entity_id=entity_id,
        priority=priority,
        payload={"eligible": eligible} if payload is None else payload,
    )


def test_queue_des_admits_high_priority_first_under_capacity() -> None:
    state = QueueRuntimeState.empty(3, capacity=2)
    kernel = QueueDESKernel(service_rate=1.0, capacity=2, time_step=1.0)

    next_state, messages, _patches, metrics = kernel.advance_to(
        state,
        1.0,
        [_claim(0, 0), _claim(1, 5), _claim(2, 2)],
        jax.random.PRNGKey(0),
    )

    statuses = np.asarray(next_state.claim_status)
    assert statuses[1] == STATUS_IN_SERVICE
    assert statuses[2] == STATUS_QUEUED
    assert statuses[0] == STATUS_REJECTED
    assert float(np.asarray(next_state.queue_length).item()) == 2.0
    assert metrics["queue/rejected_count"] == 1
    assert metrics["queue/calendar_active"] == 3
    assert kernel.next_event_time(next_state) == 2.0
    assert any(
        message.kind == KIND_QUEUE_REJECT and message.entity_id == "agent-0" for message in messages
    )
    assert any(
        message.kind == KIND_SERVICE_START and message.entity_id == "agent-1"
        for message in messages
    )

    completed_state, messages, _patches, metrics = kernel.advance_to(
        next_state,
        2.0,
        [],
        jax.random.PRNGKey(1),
    )

    statuses = np.asarray(completed_state.claim_status)
    assert statuses[1] == STATUS_COMPLETED
    assert statuses[2] == STATUS_IN_SERVICE
    assert float(np.asarray(completed_state.queue_length).item()) == 1.0
    assert metrics["queue/calendar_events_processed"] == 2
    assert any(
        message.kind == KIND_SERVICE_COMPLETE and message.entity_id == "agent-1"
        for message in messages
    )


def test_queue_des_ignores_duplicate_claims_after_completion() -> None:
    state = QueueRuntimeState.empty(1)
    kernel = QueueDESKernel(service_rate=1.0, time_step=1.0)

    completed, _messages, _patches, _metrics = kernel.advance_to(
        state,
        1.0,
        [_claim(0, 1)],
        jax.random.PRNGKey(0),
    )
    repeated, _messages, _patches, metrics = kernel.advance_to(
        completed,
        2.0,
        [_claim(0, 1)],
        jax.random.PRNGKey(1),
    )

    assert np.asarray(repeated.claim_status).tolist() == [STATUS_COMPLETED]
    assert metrics["queue/admitted_count"] == 1
    assert metrics["queue/completed_count"] == 1


def test_opt_in_service_release_completes_six_of_nine_queued_agents() -> None:
    """A one-call release serves only named queue members and keeps queue priority."""
    kernel = QueueDESKernel(service_rate=1.0, capacity=9, require_service_release=True)
    initial = QueueRuntimeState.empty(9, capacity=9)
    queued, messages, _patches, metrics = kernel.advance_to(
        initial,
        0.0,
        [_claim(slot, 10 if slot == 5 else 0) for slot in range(9)],
        jax.random.PRNGKey(0),
    )
    assert np.asarray(queued.claim_status).tolist() == [STATUS_QUEUED] * 9
    assert metrics["queue/calendar_active"] == 0
    assert not any(message.kind == KIND_SERVICE_START for message in messages)

    released, start_messages, _patches, metrics = kernel.advance_to(
        queued,
        0.0,
        [_release(f"agent-{slot}", time=0.0, priority=100 - slot) for slot in reversed(range(6))],
        jax.random.PRNGKey(1),
    )
    assert np.asarray(released.claim_status).tolist() == [
        STATUS_QUEUED,
        STATUS_QUEUED,
        STATUS_QUEUED,
        STATUS_QUEUED,
        STATUS_QUEUED,
        STATUS_IN_SERVICE,
        STATUS_QUEUED,
        STATUS_QUEUED,
        STATUS_QUEUED,
    ]
    assert metrics["queue/calendar_active"] == 11
    completed, completion_messages, _patches, metrics = kernel.advance_to(
        released,
        6.0,
        [],
        jax.random.PRNGKey(11),
    )
    statuses = np.asarray(completed.claim_status)
    assert statuses[:6].tolist() == [STATUS_COMPLETED] * 6
    assert statuses[6:].tolist() == [STATUS_QUEUED] * 3
    assert metrics["queue/admitted_count"] == 9
    assert metrics["queue/completed_count"] == 6
    assert metrics["queue/queue_length"] == 3.0
    assert [
        message.entity_id
        for message in [*start_messages, *completion_messages]
        if message.kind == KIND_SERVICE_START
    ] == ["agent-5", "agent-0", "agent-1", "agent-2", "agent-3", "agent-4"]
    assert sum(message.kind == KIND_SERVICE_COMPLETE for message in completion_messages) == 6
    assert metrics["queue/calendar_active"] == 0


def test_opt_in_release_is_not_carried_and_does_not_include_same_tick_arrivals() -> None:
    kernel = QueueDESKernel(service_rate=1.0, capacity=4, require_service_release=True)
    initial = QueueRuntimeState.empty(4, capacity=4)
    queued, _messages, _patches, metrics = kernel.advance_to(
        initial,
        0.0,
        [_claim(0, 0), _claim(1, 0)],
        jax.random.PRNGKey(2),
    )
    assert np.asarray(queued.claim_status).tolist() == [STATUS_QUEUED] * 2 + [STATUS_NONE] * 2
    assert metrics["queue/calendar_active"] == 0

    still_queued, _messages, _patches, metrics = kernel.advance_to(
        queued,
        1.0,
        [_release("agent-0", target=TARGET_ABM)],
        jax.random.PRNGKey(3),
    )
    assert np.asarray(still_queued.claim_status).tolist() == [
        STATUS_QUEUED,
        STATUS_QUEUED,
        STATUS_NONE,
        STATUS_NONE,
    ]
    assert metrics["queue/calendar_active"] == 0

    with pytest.raises(ValueError, match="subject_not_queued_at_call_start"):
        kernel.advance_to(
            still_queued,
            2.0,
            [_claim(2, 0), _release("agent-2", time=2.0)],
            jax.random.PRNGKey(4),
        )

    serving, start_messages, _patches, metrics = kernel.advance_to(
        still_queued,
        2.0,
        [_claim(2, 0), _release("agent-0", time=1.0)],
        jax.random.PRNGKey(5),
    )
    assert np.asarray(serving.claim_status).tolist() == [
        STATUS_IN_SERVICE,
        STATUS_QUEUED,
        STATUS_QUEUED,
        STATUS_NONE,
    ]
    assert [
        message.entity_id for message in start_messages if message.kind == KIND_SERVICE_START
    ] == ["agent-0"]
    assert metrics["queue/queue_length"] == 3.0
    after_completion, later_messages, _patches, _metrics = kernel.advance_to(
        serving,
        3.0,
        [],
        jax.random.PRNGKey(12),
    )
    assert np.asarray(after_completion.claim_status).tolist() == [
        STATUS_COMPLETED,
        STATUS_QUEUED,
        STATUS_QUEUED,
        STATUS_NONE,
    ]
    assert not any(message.kind == KIND_SERVICE_START for message in later_messages)


def test_opt_in_service_release_rejects_invalid_updates() -> None:
    kernel = QueueDESKernel(service_rate=1.0, capacity=3, require_service_release=True)
    initial = QueueRuntimeState.empty(3, capacity=3)
    queued, _messages, _patches, _metrics = kernel.advance_to(
        initial,
        0.0,
        [_claim(slot, 0) for slot in range(3)],
        jax.random.PRNGKey(6),
    )

    invalid_cases = (
        (
            [_release("agent-0", time=2.0)],
            1.0,
            "queue_eligibility_update_future",
        ),
        (
            [_release("agent-0", time=-1.0)],
            1.0,
            "queue_eligibility_update_stale",
        ),
        (
            [_release("agent-0", time=float("nan"))],
            1.0,
            "queue_eligibility_update_time_invalid",
        ),
        (
            [_release("agent-3")],
            1.0,
            "queue_eligibility_update_entity_out_of_range",
        ),
        (
            [_release("agent-0", payload={"eligible": 1})],
            1.0,
            "queue_eligibility_update_payload_invalid",
        ),
        (
            [_release("agent-0", payload={"eligible": True, "basis": "untyped"})],
            1.0,
            "queue_eligibility_update_payload_invalid",
        ),
        (
            [_release("agent-0", eligible=True), _release("agent-0", eligible=False)],
            1.0,
            "queue_eligibility_update_contradictory",
        ),
        (
            [_release(None)],
            1.0,
            "queue_eligibility_update_entity_invalid",
        ),
        (
            [_release("agent-0", source="other")],
            1.0,
            "queue_eligibility_update_source_invalid",
        ),
    )
    for updates, target_time, reason in invalid_cases:
        with pytest.raises(ValueError, match=reason):
            kernel.advance_to(queued, target_time, updates, jax.random.PRNGKey(7))

    advanced, _messages, _patches, _metrics = kernel.advance_to(
        queued,
        1.0,
        [],
        jax.random.PRNGKey(8),
    )
    assert np.asarray(advanced.claim_status).tolist() == [STATUS_QUEUED] * 3


def test_opt_in_service_release_rejects_stale_update_for_current_state() -> None:
    kernel = QueueDESKernel(service_rate=1.0, capacity=1, require_service_release=True)
    initial = QueueRuntimeState.empty(1, capacity=1)
    queued, _messages, _patches, _metrics = kernel.advance_to(
        initial,
        1.0,
        [_claim(0, 0)],
        jax.random.PRNGKey(9),
    )

    with pytest.raises(ValueError, match="queue_eligibility_update_stale"):
        kernel.advance_to(
            queued,
            2.0,
            [_release("agent-0", time=0.5)],
            jax.random.PRNGKey(10),
        )
