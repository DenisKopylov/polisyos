from __future__ import annotations

import asyncio
import errno
import multiprocessing
import os
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.resources import (
    ResourceReservationError,
    WorkResourceProfile,
    async_reserve_work,
    inspect_work_request,
    reserve_output_file,
    reserve_work,
)
from polisyos.core.resources import reservation as reservation_module


def _profile(
    *, capacity: int = 100, bytes_per_unit: int = 10, owner: str = "test"
) -> WorkResourceProfile:
    return WorkResourceProfile(
        owner=owner,
        work_unit="test.unit",
        memory_bytes_per_unit=bytes_per_unit,
        memory_capacity_bytes=capacity,
        memory_estimate_source="fixture.v1",
        capacity_source="fixture.v1",
    )


def test_capacity_is_independent_of_first_request_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reservation_module, "available_memory_bytes", lambda: (10_000, "fixture.v1")
    )
    first = reserve_work(profile=_profile(), requested_units=1, reservation_dir=tmp_path)
    try:
        assert first.effective_units == 1
        second = reserve_work(
            profile=_profile(owner="second"), requested_units=5, reservation_dir=tmp_path
        )
        try:
            assert second.effective_units == 5
            assert first.memory_bytes + second.memory_bytes == 60
        finally:
            second.release()
    finally:
        first.release()


def _competing_process(
    reservation_dir: str,
    barrier: Any,
    release: Any,
    result_queue: Any,
    owner: str,
) -> None:
    profile = WorkResourceProfile(
        owner=owner,
        work_unit="single.slot",
        memory_bytes_per_unit=600,
        memory_capacity_bytes=1000,
        memory_estimate_source="fixture.v1",
        capacity_source="fixture.v1",
    )
    barrier.wait(timeout=10)
    try:
        lease = reserve_work(
            profile=profile, requested_units=1, reservation_dir=Path(reservation_dir)
        )
    except ResourceReservationError as exc:
        result_queue.put((owner, False, exc.reason))
        return
    result_queue.put((owner, True, None))
    release.wait(timeout=10)
    lease.release()


def test_two_processes_cannot_reserve_one_remaining_slot(tmp_path: Path) -> None:
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    release = context.Event()
    result_queue = context.Queue()
    processes = [
        context.Process(
            target=_competing_process,
            args=(str(tmp_path), barrier, release, result_queue, owner),
        )
        for owner in ("first", "second")
    ]
    for process in processes:
        process.start()
    try:
        results = [result_queue.get(timeout=20) for _ in processes]
        assert sum(bool(result[1]) for result in results) == 1
        assert sorted(result[2] for result in results if not result[1]) == [
            "memory_capacity_exhausted"
        ]
    finally:
        release.set()
        for process in processes:
            process.join(timeout=10)
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
    assert all(process.exitcode == 0 for process in processes)


def test_preallocated_output_is_same_inode_after_rename_and_survives_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reservation_module, "available_memory_bytes", lambda: (1024 * 1024, "fixture.v1")
    )
    temporary = tmp_path / "record.tmp"
    target = tmp_path / "record.json"
    reserved = reserve_output_file(
        temporary,
        disk_bytes=16 * 1024,
        memory_bytes=1024,
        minimum_free_bytes=1024,
        reservation_dir=tmp_path / "leases",
    )
    inode = os.fstat(reserved.fileno()).st_ino
    reserved.seek(16 * 1024 - 1)
    with pytest.raises(ResourceReservationError, match="disk_reservation_exceeded"):
        reserved.write(b"ab")
    reserved.seek(0)
    reserved.write(b'{"status":"ok"}')
    reserved.truncate(len(b'{"status":"ok"}'))
    reserved.flush()
    os.fsync(reserved.fileno())
    os.replace(temporary, target)
    reserved.close()

    assert target.read_bytes() == b'{"status":"ok"}'
    assert target.stat().st_ino == inode
    assert not temporary.exists()


def test_disk_minimum_is_checked_before_creating_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reservation_module, "available_memory_bytes", lambda: (1024 * 1024, "fixture.v1")
    )
    monkeypatch.setattr(reservation_module, "_disk_capacity", lambda _: (64 * 1024, 4096))
    output = tmp_path / "uncreated.tmp"

    with pytest.raises(ResourceReservationError, match="disk_capacity_exhausted"):
        reserve_output_file(
            output,
            disk_bytes=4096,
            memory_bytes=1,
            minimum_free_bytes=64 * 1024,
            reservation_dir=tmp_path / "leases",
        )
    assert not output.exists()


@pytest.mark.parametrize("kind", ["file", "symlink"])
def test_existing_output_path_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(
        reservation_module, "available_memory_bytes", lambda: (1024 * 1024, "fixture.v1")
    )
    target = tmp_path / "existing-target"
    target.write_bytes(b"foreign bytes must survive")
    output = tmp_path / "existing.tmp"
    if kind == "file":
        output.write_bytes(b"existing path must not be truncated")
    else:
        output.symlink_to(target)
    before = output.lstat()

    with pytest.raises(ResourceReservationError, match="output_path_exists"):
        reserve_output_file(
            output,
            disk_bytes=4096,
            memory_bytes=1,
            reservation_dir=tmp_path / "leases",
        )

    after = output.lstat()
    assert (after.st_dev, after.st_ino, stat.S_IFMT(after.st_mode)) == (
        before.st_dev,
        before.st_ino,
        stat.S_IFMT(before.st_mode),
    )
    if kind == "file":
        assert output.read_bytes() == b"existing path must not be truncated"
    else:
        assert output.is_symlink()
    assert target.read_bytes() == b"foreign bytes must survive"
    assert not list((tmp_path / "leases").glob("*.lease"))


def test_output_creation_failure_does_not_unlink_a_replacement_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reservation_module, "available_memory_bytes", lambda: (1024 * 1024, "fixture.v1")
    )
    output = tmp_path / "reserved.tmp"
    moved = tmp_path / "moved-reservation.tmp"

    def replace_after_create(_fd: int, _amount: int) -> None:
        os.replace(output, moved)
        output.write_bytes(b"foreign replacement")

    monkeypatch.setattr(reservation_module, "_preallocate", replace_after_create)
    with pytest.raises(ResourceReservationError, match="output_path_identity_changed"):
        reserve_output_file(
            output,
            disk_bytes=4096,
            memory_bytes=1,
            reservation_dir=tmp_path / "leases",
        )

    assert output.read_bytes() == b"foreign replacement"
    assert moved.exists()
    assert not list((tmp_path / "leases").glob("*.lease"))
    moved.unlink()


def test_output_cleanup_failure_still_releases_memory_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reservation_module, "available_memory_bytes", lambda: (1024 * 1024, "fixture.v1")
    )
    output = tmp_path / "reserved.tmp"
    original_unlink = Path.unlink

    def fail_owned_output_unlink(path: Path, *args: object, **kwargs: object) -> None:
        if path == output:
            raise PermissionError("fixture cleanup failure")
        original_unlink(path, *args, **kwargs)

    def fail_preallocation(_fd: int, _amount: int) -> None:
        raise OSError(errno.ENOSPC, "fixture full disk")

    monkeypatch.setattr(Path, "unlink", fail_owned_output_unlink)
    monkeypatch.setattr(reservation_module, "_preallocate", fail_preallocation)
    with pytest.raises(ResourceReservationError, match="output_cleanup_failed"):
        reserve_output_file(
            output,
            disk_bytes=4096,
            memory_bytes=1,
            reservation_dir=tmp_path / "leases",
        )

    assert output.exists()
    assert not list((tmp_path / "leases").glob("*.lease"))


def test_discard_releases_lease_without_deleting_replacement_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reservation_module, "available_memory_bytes", lambda: (1024 * 1024, "fixture.v1")
    )
    output = tmp_path / "reserved.tmp"
    moved = tmp_path / "moved-reservation.tmp"
    reserved = reserve_output_file(
        output,
        disk_bytes=4096,
        memory_bytes=1,
        reservation_dir=tmp_path / "leases",
    )
    os.replace(output, moved)
    output.write_bytes(b"replacement must survive discard")

    with pytest.raises(ResourceReservationError, match="output_path_identity_changed"):
        reserved.discard()

    assert output.read_bytes() == b"replacement must survive discard"
    assert not list((tmp_path / "leases").glob("*.lease"))
    moved.unlink()


def test_registry_permissions_refuse_without_changing_existing_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reservation_module, "available_memory_bytes", lambda: (10_000, "fixture.v1")
    )
    registry = tmp_path / "shared-registry"
    registry.mkdir(mode=0o755)
    registry.chmod(0o755)
    before = stat.S_IMODE(registry.stat().st_mode)

    with pytest.raises(ResourceReservationError, match="resource_registry_permissions_invalid"):
        reserve_work(profile=_profile(), requested_units=1, reservation_dir=registry)

    assert stat.S_IMODE(registry.stat().st_mode) == before


def test_lease_release_does_not_remove_replacement_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reservation_module, "available_memory_bytes", lambda: (10_000, "fixture.v1")
    )
    registry = tmp_path / "leases"
    lease = reserve_work(profile=_profile(), requested_units=1, reservation_dir=registry)
    moved = tmp_path / "moved-lease"
    os.replace(lease.path, moved)
    lease.path.write_bytes(b"foreign lease replacement")

    lease.release()

    assert lease.path.read_bytes() == b"foreign lease replacement"
    assert moved.exists()
    moved.unlink()
    lease.path.unlink()


def test_registry_scan_refuses_symlink_record_without_removing_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reservation_module, "available_memory_bytes", lambda: (10_000, "fixture.v1")
    )
    registry = tmp_path / "leases"
    registry.mkdir(mode=0o700)
    target = tmp_path / "foreign-record"
    target.write_bytes(b"foreign lease bytes")
    record = registry / "foreign.lease"
    record.symlink_to(target)

    with pytest.raises(ResourceReservationError, match="resource_lease_state_unknown"):
        reserve_work(profile=_profile(), requested_units=1, reservation_dir=registry)

    assert record.is_symlink()
    assert target.read_bytes() == b"foreign lease bytes"


def test_unknown_host_memory_never_becomes_zero_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable() -> tuple[int, str]:
        raise ResourceReservationError("host_memory_capacity_unknown")

    monkeypatch.setattr(reservation_module, "available_memory_bytes", unavailable)
    with pytest.raises(ResourceReservationError, match="host_memory_capacity_unknown"):
        reserve_work(profile=_profile(), requested_units=1, reservation_dir=tmp_path)


def test_profile_rejects_nonpositive_and_noncanonical_values() -> None:
    with pytest.raises(ValueError):
        _profile(bytes_per_unit=0)
    with pytest.raises(ValueError):
        WorkResourceProfile(
            owner=" test",
            work_unit="test.unit",
            memory_bytes_per_unit=1,
            memory_capacity_bytes=1,
            memory_estimate_source="fixture.v1",
            capacity_source="fixture.v1",
        )


@pytest.mark.asyncio
async def test_repeated_cancellation_during_acquire_releases_late_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = threading.Event()
    finish_acquire = threading.Event()
    released = threading.Event()

    class Lease:
        def release(self) -> None:
            released.set()

    def slow_reserve_work(**_: object) -> Lease:
        entered.set()
        assert finish_acquire.wait(5)
        return Lease()

    monkeypatch.setattr(reservation_module, "reserve_work", slow_reserve_work)

    async def use_reservation() -> None:
        async with async_reserve_work(
            profile=_profile(), requested_units=1, reservation_dir=tmp_path
        ):
            pytest.fail("cancelled acquisition must not enter the work body")

    task = asyncio.create_task(use_reservation())
    assert await asyncio.to_thread(entered.wait, 3)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    finish_acquire.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert released.wait(3)


@pytest.mark.asyncio
async def test_repeated_cancellation_during_release_waits_for_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release_started = threading.Event()
    finish_release = threading.Event()
    released = threading.Event()

    class Lease:
        def release(self) -> None:
            release_started.set()
            assert finish_release.wait(5)
            released.set()

    monkeypatch.setattr(reservation_module, "reserve_work", lambda **_: Lease())

    async def use_reservation() -> None:
        async with async_reserve_work(
            profile=_profile(), requested_units=1, reservation_dir=tmp_path
        ):
            pass

    task = asyncio.create_task(use_reservation())
    assert await asyncio.to_thread(release_started.wait, 3)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    finish_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert released.wait(3)


@pytest.mark.asyncio
async def test_durable_fifo_blocks_immediate_bypass_and_borrows_parent_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reservation_module, "available_memory_bytes", lambda: (10_000, "fixture.v1")
    )
    profile = _profile(capacity=10, bytes_per_unit=10)
    registry = tmp_path / "leases"
    holder = reserve_work(profile=profile, requested_units=1, reservation_dir=registry)
    first_id = "a" * 64
    second_id = "b" * 64
    first_entered = asyncio.Event()
    second_queued = asyncio.Event()
    let_first_finish = asyncio.Event()
    second_entered = asyncio.Event()
    let_second_finish = asyncio.Event()
    output = tmp_path / "node-output.tmp"
    nested_output = tmp_path / "nested-output.tmp"
    deadline = time.time_ns() + 5_000_000_000

    async def first_worker() -> None:
        async with async_reserve_work(
            profile=profile,
            requested_units=1,
            reservation_dir=registry,
            request_id=first_id,
            deadline_ns=deadline,
        ):
            first_entered.set()
            await second_queued.wait()
            reserved = reserve_output_file(
                output,
                disk_bytes=4096,
                memory_bytes=6,
            )
            reserved.write(b"parent lease covers this buffer")
            reserved.truncate(reserved.tell())
            with pytest.raises(
                ResourceReservationError, match="nested_resource_exceeds_parent_lease"
            ):
                reserve_output_file(
                    nested_output,
                    disk_bytes=4096,
                    memory_bytes=6,
                )
            reserved.close()
            nested = reserve_output_file(
                nested_output,
                disk_bytes=4096,
                memory_bytes=6,
            )
            nested.close()
            child_profile = _profile(capacity=10, bytes_per_unit=6, owner="child")
            child = reserve_work(profile=child_profile, requested_units=1, reservation_dir=registry)
            assert child.effective_units == 1 and child.memory_bytes == 6
            child.release()
            with pytest.raises(
                ResourceReservationError, match="nested_resource_exceeds_parent_lease"
            ):
                reserve_work(profile=child_profile, requested_units=2, reservation_dir=registry)
            oversized_profile = _profile(capacity=20, bytes_per_unit=11, owner="oversized-child")
            with pytest.raises(
                ResourceReservationError, match="nested_resource_exceeds_parent_lease"
            ):
                reserve_work(
                    profile=oversized_profile,
                    requested_units=1,
                    reservation_dir=registry,
                )
            await let_first_finish.wait()

    async def second_worker() -> None:
        async with async_reserve_work(
            profile=profile,
            requested_units=1,
            reservation_dir=registry,
            request_id=second_id,
            deadline_ns=deadline,
        ):
            second_entered.set()
            await let_second_finish.wait()

    first_task = asyncio.create_task(first_worker())
    second_task: asyncio.Task[None] | None = None
    try:
        for _ in range(300):
            status = inspect_work_request(request_id=first_id, reservation_dir=registry)
            if status is not None:
                break
            await asyncio.sleep(0.01)
        assert status is not None and status.state == "waiting" and status.attached
        second_task = asyncio.create_task(second_worker())
        for _ in range(300):
            second_status = inspect_work_request(request_id=second_id, reservation_dir=registry)
            if second_status is not None:
                break
            await asyncio.sleep(0.01)
        assert second_status is not None and second_status.attached
        assert second_status.state == "waiting"
        assert second_status.sequence > status.sequence
        second_queued.set()
        holder.release()
        await asyncio.wait_for(first_entered.wait(), timeout=3)
        active = inspect_work_request(request_id=first_id, reservation_dir=registry)
        assert active is not None and active.state == "active" and active.attached
        assert output.read_bytes() == b"parent lease covers this buffer"
        with pytest.raises(
            ResourceReservationError,
            match="resource_wait_queue_has_preceding_request",
        ):
            reserve_work(profile=profile, requested_units=1, reservation_dir=registry)
        let_first_finish.set()
        await asyncio.wait_for(second_entered.wait(), timeout=3)
        let_second_finish.set()
        await asyncio.wait_for(first_task, timeout=3)
        await asyncio.wait_for(second_task, timeout=3)
    finally:
        holder.release()
        let_first_finish.set()
        let_second_finish.set()
        if second_task is not None and not second_task.done():
            second_task.cancel()
        if not first_task.done():
            first_task.cancel()
        await asyncio.gather(
            first_task, *([second_task] if second_task else []), return_exceptions=True
        )


@pytest.mark.asyncio
async def test_durable_request_reattaches_with_original_sequence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reservation_module, "available_memory_bytes", lambda: (10_000, "fixture.v1")
    )
    profile = _profile()
    registry = tmp_path / "leases"
    request_id = "c" * 64
    deadline = time.time_ns() + 5_000_000_000
    ticket = reservation_module._create_or_attach_ticket(
        profile=profile,
        request_id=request_id,
        deadline_ns=deadline,
        root=reservation_module._root_path(registry),
    )
    original_sequence = ticket.sequence
    os.close(ticket.lock_fd)  # model a process exiting while its durable ticket remains
    detached = inspect_work_request(request_id=request_id, reservation_dir=registry)
    assert detached is not None and not detached.attached

    resumed_profile = _profile(capacity=500)
    async with async_reserve_work(
        profile=resumed_profile,
        requested_units=1,
        reservation_dir=registry,
        request_id=request_id,
        deadline_ns=deadline,
    ):
        active = inspect_work_request(request_id=request_id, reservation_dir=registry)
        assert active is not None and active.attached and active.state == "active"
        assert active.sequence == original_sequence
    assert inspect_work_request(request_id=request_id, reservation_dir=registry) is None
    assert not (registry / f"waiter-{request_id}.lock").exists()


@pytest.mark.asyncio
async def test_nested_ticketed_wait_refuses_before_creating_child_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reservation_module, "available_memory_bytes", lambda: (10_000, "fixture.v1")
    )
    registry = tmp_path / "leases"
    profile = _profile()
    parent_id = "7" * 64
    child_id = "8" * 64
    async with async_reserve_work(
        profile=profile,
        requested_units=1,
        reservation_dir=registry,
        request_id=parent_id,
        deadline_ns=time.time_ns() + 5_000_000_000,
    ):
        with pytest.raises(
            ResourceReservationError, match="nested_ticketed_reservation_not_supported"
        ):
            async with async_reserve_work(
                profile=profile,
                requested_units=1,
                reservation_dir=registry,
                request_id=child_id,
                deadline_ns=time.time_ns() + 5_000_000_000,
            ):
                pytest.fail("nested ticketed work must not start")
        assert inspect_work_request(request_id=child_id, reservation_dir=registry) is None


@pytest.mark.asyncio
async def test_cancelled_durable_waiter_is_removed_and_releases_its_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reservation_module, "available_memory_bytes", lambda: (10_000, "fixture.v1")
    )
    profile = _profile(capacity=10, bytes_per_unit=10)
    registry = tmp_path / "leases"
    holder = reserve_work(profile=profile, requested_units=1, reservation_dir=registry)
    request_id = "d" * 64

    async def wait_forever() -> None:
        async with async_reserve_work(
            profile=profile,
            requested_units=1,
            reservation_dir=registry,
            request_id=request_id,
            deadline_ns=time.time_ns() + 5_000_000_000,
            poll_interval_seconds=0.01,
        ):
            pytest.fail("full capacity must keep the queued request waiting")

    task = asyncio.create_task(wait_forever())
    try:
        for _ in range(300):
            status = inspect_work_request(request_id=request_id, reservation_dir=registry)
            if status is not None:
                break
            await asyncio.sleep(0.01)
        assert status is not None and status.attached and status.state == "waiting"
        task.cancel()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=3)
        assert inspect_work_request(request_id=request_id, reservation_dir=registry) is None
    finally:
        holder.release()


@pytest.mark.asyncio
async def test_many_waiters_do_not_occupy_default_executor_threads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reservation_module, "available_memory_bytes", lambda: (10_000, "fixture.v1")
    )
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=2))
    profile = _profile(capacity=10, bytes_per_unit=10)
    registry = tmp_path / "leases"
    holder = reserve_work(profile=profile, requested_units=1, reservation_dir=registry)
    request_ids = ["e" * 64, "f" * 64, "0" * 64]
    entered: list[str] = []
    release_events = {request_id: asyncio.Event() for request_id in request_ids}

    async def waiter(request_id: str) -> None:
        async with async_reserve_work(
            profile=profile,
            requested_units=1,
            reservation_dir=registry,
            request_id=request_id,
            deadline_ns=time.time_ns() + 5_000_000_000,
            poll_interval_seconds=0.01,
        ):
            entered.append(request_id)
            await release_events[request_id].wait()

    tasks = [asyncio.create_task(waiter(request_id)) for request_id in request_ids]
    try:
        for request_id in request_ids:
            for _ in range(300):
                status = inspect_work_request(request_id=request_id, reservation_dir=registry)
                if status is not None:
                    break
                await asyncio.sleep(0.01)
            assert status is not None and status.state == "waiting" and status.attached

        try:
            await asyncio.wait_for(asyncio.to_thread(holder.release), timeout=2)
        except TimeoutError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            holder.release()
            pytest.fail("waiting requests occupied every default executor thread")

        for index in range(len(request_ids)):
            for _attempt in range(300):
                if len(entered) > index:
                    break
                await asyncio.sleep(0.01)
            assert len(entered) > index
            release_events[entered[index]].set()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=3)
    finally:
        holder.release()
        for release_event in release_events.values():
            release_event.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def test_expired_detached_ticket_is_reaped_without_touching_live_tickets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reservation_module, "available_memory_bytes", lambda: (10_000, "fixture.v1")
    )
    registry = tmp_path / "leases"
    profile = _profile()
    request_id = "9" * 64
    ticket = reservation_module._create_or_attach_ticket(
        profile=profile,
        request_id=request_id,
        deadline_ns=time.time_ns() + 5_000_000_000,
        root=reservation_module._root_path(registry),
    )
    os.close(ticket.lock_fd)
    record_path, lock_path = reservation_module._request_paths(registry, request_id)
    current = reservation_module._read_request_record(registry, request_id)
    assert current is not None
    expired_record, _identity = current
    expired_record["deadline_ns"] = time.time_ns() - 1
    reservation_module._write_private_json(registry, record_path, expired_record)

    lease = reserve_work(profile=profile, requested_units=1, reservation_dir=registry)
    try:
        assert not record_path.exists()
        assert not lock_path.exists()
    finally:
        lease.release()
