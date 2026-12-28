"""Bounded task admission for wide Foundry method levels."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import NAMESPACE_DNS, uuid5

import pytest

from polisyos.foundry.methods.backends.async_chain_executor import AsyncChainExecutor


async def _run_level(executor, ids):
    return await executor._execute_level(
        level=ids,
        chain=MagicMock(),
        state={},
        params_map={},
        slot_outputs={},
        fx_rate_provider=None,
        timeout_per_node=None,
        registry=MagicMock(),
        dispatcher=MagicMock(),
        seed=0,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("parallelism", [1, 3])
async def test_wide_level_only_allocates_workers_and_preserves_order(monkeypatch, parallelism):
    executor = AsyncChainExecutor(max_parallelism=parallelism)
    ids = [uuid5(NAMESPACE_DNS, str(index)) for index in range(1001)]
    calls = []
    active = 0
    peak_active = 0
    peak_workers = 0

    async def dispatch_node(*, node_id, **kwargs):
        nonlocal active, peak_active, peak_workers
        del kwargs
        calls.append(node_id)
        active += 1
        peak_active = max(peak_active, active)
        peak_workers = max(
            peak_workers,
            sum(
                "_execute_level.<locals>._worker" in task.get_coro().__qualname__
                for task in asyncio.all_tasks()
            ),
        )
        await asyncio.sleep(0)
        active -= 1
        return SimpleNamespace(output=str(node_id))

    monkeypatch.setattr(executor, "_dispatch_node", dispatch_node)
    result = await _run_level(executor, ids)
    assert calls == ids
    assert [node_id for node_id, _ in result.results] == ids
    assert [value.output for _, value in result.results] == list(map(str, ids))
    assert len(result.dispatch_timings) == 1001
    assert not result.errors
    assert peak_active == peak_workers == parallelism


@pytest.mark.asyncio
async def test_immediate_nodes_yield_to_a_small_waiting_run(monkeypatch):
    executor = AsyncChainExecutor(max_parallelism=1)
    ids = [uuid5(NAMESPACE_DNS, str(index)) for index in range(30)]
    other_run_ready = asyncio.Event()
    observed = []

    async def dispatch_node(*, node_id, **kwargs):
        del kwargs
        if node_id == ids[0]:
            asyncio.get_running_loop().call_soon(other_run_ready.set)
        if node_id == ids[1]:
            observed.append(other_run_ready.is_set())
        return SimpleNamespace(output=str(node_id))

    monkeypatch.setattr(executor, "_dispatch_node", dispatch_node)
    await _run_level(executor, ids)
    assert observed == [True]


@pytest.mark.asyncio
async def test_cancel_stops_active_workers_before_waiting_nodes_start(monkeypatch):
    executor = AsyncChainExecutor(max_parallelism=3)
    ids = [uuid5(NAMESPACE_DNS, str(index)) for index in range(20)]
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []
    finished = []

    async def dispatch_node(*, node_id, **kwargs):
        del kwargs
        calls.append(node_id)
        if len(calls) == 3:
            started.set()
        try:
            await release.wait()
        finally:
            finished.append(node_id)
        return SimpleNamespace(output=str(node_id))

    monkeypatch.setattr(executor, "_dispatch_node", dispatch_node)
    task = asyncio.create_task(_run_level(executor, ids))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == ids[:3]
    assert set(finished) == set(ids[:3])


@pytest.mark.parametrize("value", [0, -1, True, 1.5, "4"])
def test_invalid_parallelism_is_rejected(value):
    with pytest.raises(ValueError, match="positive integer"):
        AsyncChainExecutor(max_parallelism=value)


def test_resource_profile_requires_a_selected_operation_timeout():
    from polisyos.core.resources import WorkResourceProfile

    profile = WorkResourceProfile(
        owner="test.foundry.timeout",
        work_unit="method_dispatch",
        memory_bytes_per_unit=1,
        memory_capacity_bytes=1,
        memory_estimate_source="test.measurement",
        capacity_source="test.capacity",
    )
    with pytest.raises(ValueError, match="resource_execution_timeout_required"):
        AsyncChainExecutor(resource_profile=profile)
    with pytest.raises(ValueError, match="resource_absolute_deadline_required"):
        AsyncChainExecutor(resource_profile=profile, operation_timeout_s=60)
