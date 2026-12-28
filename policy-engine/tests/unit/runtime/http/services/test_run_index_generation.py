from __future__ import annotations

import os
import shutil
import threading
import time
from asyncio import CancelledError
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from pathlib import Path
from types import SimpleNamespace

import pytest

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, PutOptions, SchemaInfo
from polisyos.core.artifacts.manifest import ProducerInfo
from polisyos.core.run.context import RunContext
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.http.resilience import guard_runtime_cas
from polisyos.runtime.http.services import run_index
from polisyos.runtime.http.services.run_index import RunIndexService

TENANT_ID = "tenant-run-index"
CELL_ID = "cell-run-index"


def _persist_owned_run(
    store: FileSystemCAS,
    core_runs_root: Path,
    registry_ref: ArtifactRef,
    *,
    marker: str,
) -> tuple[str, str]:
    run_id = f"R_run_index_{marker}"
    with tenant_scope(None, tenant_id=TENANT_ID, cell_id=CELL_ID):
        ref = store.put_json(
            {"marker": marker},
            PutOptions(
                kind="test.run_index.root",
                media_type="application/json",
                schema=SchemaInfo(name="test.run_index.root", version="1.0"),
            ),
            return_selected_profile=True,
        )
        store.record_artifact_owner(
            ref.artifact_id,
            tenant_id=TENANT_ID,
            cell_id=CELL_ID,
            writer="test_run_index_generation",
        )
        run = RunContext.start(
            store,
            registry_ref,
            producer=ProducerInfo(component="tests.run_index", version="1.0"),
            run_dir=core_runs_root / run_id,
            run_id=run_id,
            tenant_id=TENANT_ID,
            cell_id=CELL_ID,
        )
        run.add_output(ref)
        manifest_ref = run.finalize(status="completed")
        store.record_artifact_owner(
            manifest_ref.artifact_id,
            tenant_id=TENANT_ID,
            cell_id=CELL_ID,
            writer="test_run_index_generation",
        )
    return run_id, str(ref.artifact_id)


def _persist_control_job_run(
    store: FileSystemCAS,
    core_runs_root: Path,
    registry_ref: ArtifactRef,
    *,
    run_id: str,
    control_job_id: str | None,
    outputs: tuple[ArtifactRef, ...] = (),
    inputs: tuple[ArtifactRef, ...] = (),
    tenant_id: str = TENANT_ID,
    cell_id: str = CELL_ID,
) -> None:
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        run = RunContext.start(
            store,
            registry_ref,
            producer=ProducerInfo(component="tests.run_index_job_output", version="1.0"),
            run_dir=core_runs_root / run_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        if control_job_id is not None:
            run.update_manifest(control_job_id=control_job_id)
        for ref in inputs:
            run.add_input(ref)
        for ref in outputs:
            run.add_output(ref)
        manifest_ref = run.finalize(status="completed")
        store.record_artifact_owner(
            manifest_ref.artifact_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            writer="test_run_index_job_output",
        )


def _store_and_registry(tmp_path: Path) -> tuple[FileSystemCAS, Path, ArtifactRef]:
    store = FileSystemCAS(tmp_path / "cas", tenant_id=TENANT_ID, cell_id=CELL_ID)
    core_runs_root = tmp_path / "runs"
    core_runs_root.mkdir()
    with tenant_scope(None, tenant_id=TENANT_ID, cell_id=CELL_ID):
        registry_ref = store.put_json(
            {"registry": {}},
            PutOptions(
                kind="core.registry_bundle",
                media_type="application/json",
                schema=SchemaInfo(name="core.registry_bundle", version="1.0"),
            ),
            return_selected_profile=True,
        )
    return store, core_runs_root, registry_ref


def test_catalogue_and_owner_lookup_extend_beyond_decoded_cache_limit(tmp_path: Path) -> None:
    store, core_runs_root, registry_ref = _store_and_registry(tmp_path)
    target_run_id = ""
    target_artifact_id = ""
    for index in range(3):
        run_id, artifact_id = _persist_owned_run(
            store,
            core_runs_root,
            registry_ref,
            marker=f"catalogue-{index}",
        )
        if run_id > target_run_id:
            target_run_id = run_id
            target_artifact_id = artifact_id

    index = RunIndexService(
        store=store,
        core_runs_root=core_runs_root,
        max_cached_runs=1,
    )

    summaries, page = index.list_runs(limit=2, tenant_id=TENANT_ID)
    visible_run_ids = {summary.run_id for summary in summaries}
    cursor = page.next_cursor
    while cursor is not None:
        summaries, next_page = index.list_runs(
            limit=2,
            cursor=cursor,
            tenant_id=TENANT_ID,
        )
        assert next_page.total == page.total
        visible_run_ids.update(summary.run_id for summary in summaries)
        cursor = next_page.next_cursor
    assert target_run_id in visible_run_ids
    assert page.total >= 3
    assert index.get_run(target_run_id).details.tenant_id == TENANT_ID
    assert index.get_artifact_tenant(target_artifact_id) == TENANT_ID
    assert len(index._snapshot.decoded_cache) <= 1

    shutil.rmtree(core_runs_root / target_run_id)
    index.refresh(force=True)
    with pytest.raises(KeyError):
        index.get_run(target_run_id)
    assert index.get_artifact_tenant(target_artifact_id) is None
    _, reduced_page = index.list_runs(limit=200, tenant_id=TENANT_ID)
    assert reduced_page.total == page.total - 1


def test_shared_cursor_rejoins_only_the_issued_run_order_on_another_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Interleaved workers recheck scope, membership and current source bindings."""
    store, root, registry_ref = _store_and_registry(tmp_path)
    ids = [
        _persist_owned_run(store, root, registry_ref, marker=marker)[0]
        for marker in ("pair-b", "pair-c", "pair-d")
    ]
    monkeypatch.setattr(run_index, "_entry_sort_key", lambda entry: (0.0, entry.run_id))

    def worker() -> RunIndexService:
        return RunIndexService(
            store=store,
            core_runs_root=root,
            cursor_database=tmp_path / "continuations.sqlite",
            refresh_ttl_seconds=600,
        )

    a = worker()
    first, page = a.list_runs(limit=1, tenant_id=TENANT_ID, cell_id=CELL_ID)
    assert first[0].run_id == ids[0] and page.next_cursor
    _persist_owned_run(store, root, registry_ref, marker="pair-a")
    b = worker()
    with pytest.raises(run_index.RunIndexCursorError, match="filter_mismatch"):
        b.list_runs(cursor=page.next_cursor, tenant_id=TENANT_ID, cell_id="another-cell")
    second, more = b.list_runs(
        limit=1, cursor=page.next_cursor, tenant_id=TENANT_ID, cell_id=CELL_ID
    )
    assert second[0].run_id == ids[1]
    assert more.total == 3 and more.next_cursor
    last, done = a.list_runs(limit=1, cursor=more.next_cursor, tenant_id=TENANT_ID, cell_id=CELL_ID)
    assert last[0].run_id == ids[2]
    assert done.next_cursor is None and done.total == 3
    assert ids[1] in b._snapshot.decoded_cache
    missing = b._snapshot.entries_by_id[ids[1]].run_dir
    missing.rename(tmp_path / "withdrawn")
    with pytest.raises(run_index.RunIndexCursorError, match="snapshot_stale"):
        b.list_runs(limit=1, cursor=page.next_cursor, tenant_id=TENANT_ID, cell_id=CELL_ID)
    with pytest.raises(run_index.RunIndexCursorError, match="snapshot_stale"):
        worker().list_runs(limit=1, cursor=page.next_cursor, tenant_id=TENANT_ID, cell_id=CELL_ID)


def test_shared_cursor_rejects_reordered_membership_and_unavailable_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken lease cannot silently fall back to a fresh listing."""
    store, root, registry_ref = _store_and_registry(tmp_path)
    for marker in ("binding-a", "binding-b"):
        _persist_owned_run(store, root, registry_ref, marker=marker)
    index = RunIndexService(
        store=store, core_runs_root=root, cursor_database=tmp_path / "leases.sqlite"
    )
    _, page = index.list_runs(limit=1, tenant_id=TENANT_ID)
    assert page.next_cursor is not None and index._shared_cursors is not None
    source = index._shared_cursors.read

    def reordered(key: str) -> tuple[str, tuple[str, ...]]:
        row = source(key)
        assert row is not None
        generation, ids = row
        return generation, tuple(reversed(ids))

    monkeypatch.setattr(index._shared_cursors, "read", reordered)
    with pytest.raises(run_index.RunIndexCursorError, match="snapshot_stale"):
        index.list_runs(limit=1, tenant_id=TENANT_ID, cursor=page.next_cursor)

    def unavailable(key: str) -> None:
        raise run_index.RunCursorStoreError(key)

    monkeypatch.setattr(index._shared_cursors, "read", unavailable)
    with pytest.raises(run_index.RunIndexCursorError, match="snapshot_store_unavailable"):
        index.list_runs(limit=1, tenant_id=TENANT_ID, cursor=page.next_cursor)


def test_run_cursor_keeps_catalogue_generation_when_a_new_run_is_inserted(
    tmp_path: Path, monkeypatch
) -> None:
    store, core_runs_root, registry_ref = _store_and_registry(tmp_path)
    run_ids = [
        _persist_owned_run(store, core_runs_root, registry_ref, marker=marker)[0]
        for marker in ("cursor-a", "cursor-b", "cursor-c")
    ]
    monkeypatch.setattr(run_index, "_entry_sort_key", lambda entry: (0.0, entry.run_id))
    index = RunIndexService(
        store=store,
        core_runs_root=core_runs_root,
        refresh_ttl_seconds=60,
        max_cached_runs=1,
    )

    first, first_page = index.list_runs(limit=1, tenant_id=TENANT_ID, cell_id=CELL_ID)
    assert first[0].run_id == sorted(run_ids)[0]
    assert first_page.next_cursor is not None
    generation_ref = run_index._decode_list_cursor(first_page.next_cursor)["generation_ref"]

    inserted_run_id, _ = _persist_owned_run(
        store,
        core_runs_root,
        registry_ref,
        marker="cursor-0",
    )
    assert inserted_run_id not in run_ids
    index.refresh(force=True)

    observed = [first[0].run_id]
    cursor = first_page.next_cursor
    while cursor is not None:
        page_items, page = index.list_runs(
            limit=1,
            cursor=cursor,
            tenant_id=TENANT_ID,
            cell_id=CELL_ID,
        )
        assert page.total == len(run_ids)
        if page_items:
            observed.append(page_items[0].run_id)
        cursor = page.next_cursor
    assert observed == sorted(run_ids)
    assert inserted_run_id not in observed
    assert generation_ref in index._cursor_snapshots
    pinned = index._cursor_snapshots[generation_ref][1]
    assert pinned is not index._snapshot
    assert pinned.decoded_cache is index._snapshot.decoded_cache
    assert len(pinned.decoded_cache) <= 1


def test_run_cursor_continues_beyond_128_and_keeps_last_exception_visible(
    tmp_path: Path, monkeypatch
) -> None:
    store, core_runs_root, registry_ref = _store_and_registry(tmp_path)
    run_ids = [
        _persist_owned_run(store, core_runs_root, registry_ref, marker=f"bulk-{position:03}")[0]
        for position in range(128)
    ]
    exception_run_id, _ = _persist_owned_run(
        store,
        core_runs_root,
        registry_ref,
        marker="zzz-exception",
    )
    run_ids.append(exception_run_id)
    monkeypatch.setattr(run_index, "_entry_sort_key", lambda entry: (0.0, entry.run_id))
    index = RunIndexService(
        store=store,
        core_runs_root=core_runs_root,
        max_cached_runs=1,
        refresh_ttl_seconds=60,
    )

    first_page_items, first_page = index.list_runs(limit=128, tenant_id=TENANT_ID, cell_id=CELL_ID)
    assert first_page.count == 128
    assert first_page.total == 129
    assert first_page.next_cursor is not None
    assert exception_run_id not in {item.run_id for item in first_page_items}

    final_page_items, final_page = index.list_runs(
        limit=128,
        cursor=first_page.next_cursor,
        tenant_id=TENANT_ID,
        cell_id=CELL_ID,
    )
    assert [item.run_id for item in final_page_items] == [exception_run_id]
    assert final_page.total == 129
    assert final_page.next_cursor is None

    # A comparison used to inspect only the first hundred catalogue entries.
    base = index.get_run(run_ids[0])
    arguments = {"base": base, "recipient_ref": "reviewer", "temporal_ref": "edition-a"}
    head, page = index.comparison_page(**arguments, limit=100)
    assert page.next_cursor and page.count == 100 and page.total == 128
    assert exception_run_id not in {entry.run_id for entry in head}
    for change in (
        {"base": index.get_run(run_ids[1])},
        {"recipient_ref": "another-reviewer"},
        {"temporal_ref": "edition-b"},
    ):
        with pytest.raises(run_index.RunIndexCursorError, match="filter_mismatch"):
            index.comparison_page(**(arguments | change), cursor=page.next_cursor)
    with pytest.raises(run_index.RunIndexCursorError, match="invalid"):
        index.comparison_page(**arguments, cursor="100")
    with pytest.raises(run_index.RunIndexCursorError, match="filter_mismatch"):
        index.comparison_page(**arguments, cursor=first_page.next_cursor)
    tail, remaining = index.comparison_page(**arguments, limit=52, cursor=page.next_cursor)
    assert remaining.count == 28 and remaining.total == 128
    assert remaining.next_cursor is None
    assert [entry.run_id for entry in head + tail] == run_ids[1:]


def test_run_cursor_binds_filter_and_rejects_changed_generation_rows(tmp_path: Path) -> None:
    store, core_runs_root, registry_ref = _store_and_registry(tmp_path)
    run_ids = [
        _persist_owned_run(store, core_runs_root, registry_ref, marker=f"cursor-stale-{n}")[0]
        for n in range(3)
    ]
    index = RunIndexService(
        store=store,
        core_runs_root=core_runs_root,
        refresh_ttl_seconds=60,
        max_cached_runs=1,
    )
    _, first_page = index.list_runs(limit=1, tenant_id=TENANT_ID, cell_id=CELL_ID)
    assert first_page.next_cursor is not None

    with pytest.raises(run_index.RunIndexCursorError, match="filter_mismatch"):
        index.list_runs(
            limit=1,
            cursor=first_page.next_cursor,
            tenant_id=TENANT_ID,
            cell_id="different-cell",
        )

    stale_run_id = index._snapshot.ordered_entries[1].run_id
    assert stale_run_id not in index._snapshot.decoded_cache
    shutil.rmtree(index._snapshot.entries_by_id[stale_run_id].run_dir)
    index.refresh(force=True)
    with pytest.raises(run_index.RunIndexCursorError, match="snapshot_stale"):
        index.list_runs(
            limit=1,
            cursor=first_page.next_cursor,
            tenant_id=TENANT_ID,
            cell_id=CELL_ID,
        )


def test_run_cursor_expiry_is_explicit_and_integer_cursor_remains_compatible(
    tmp_path: Path,
) -> None:
    store, core_runs_root, registry_ref = _store_and_registry(tmp_path)
    for marker in ("cursor-legacy-a", "cursor-legacy-b", "cursor-legacy-c"):
        _persist_owned_run(store, core_runs_root, registry_ref, marker=marker)
    index = RunIndexService(
        store=store,
        core_runs_root=core_runs_root,
        refresh_ttl_seconds=60,
        cursor_snapshot_ttl_seconds=0.1,
    )

    page_items, first_page = index.list_runs(limit=1, tenant_id=TENANT_ID)
    assert page_items and first_page.next_cursor is not None
    legacy_items, legacy_page = index.list_runs(limit=1, cursor="1", tenant_id=TENANT_ID)
    assert legacy_page.cursor == "1" and legacy_items

    time.sleep(0.12)
    with pytest.raises(run_index.RunIndexCursorError, match="snapshot_expired"):
        index.list_runs(limit=1, cursor=first_page.next_cursor, tenant_id=TENANT_ID)


def test_expired_run_cursor_cannot_revive_or_prevent_a_new_first_page(
    tmp_path: Path, monkeypatch
) -> None:
    """Separate the snapshot cache lifetime from each cursor retention window."""
    store, root, registry_ref = _store_and_registry(tmp_path)
    for marker in ("renew-a", "renew-b", "renew-c"):
        _persist_owned_run(store, root, registry_ref, marker=marker)
    now = 1000.0
    monkeypatch.setattr(
        run_index,
        "time",
        SimpleNamespace(monotonic=lambda: now, perf_counter=time.perf_counter),
    )
    index = RunIndexService(
        store=store, core_runs_root=root, refresh_ttl_seconds=60, cursor_snapshot_ttl_seconds=5
    )
    _, first = index.list_runs(limit=1, tenant_id=TENANT_ID)
    old_cursor = first.next_cursor
    assert old_cursor is not None
    now += 4
    index.refresh(force=True)
    _, continuation = index.list_runs(limit=1, cursor=old_cursor, tenant_id=TENANT_ID)
    assert continuation.next_cursor is not None
    now += 2
    for expired in (old_cursor, continuation.next_cursor):
        with pytest.raises(run_index.RunIndexCursorError, match="snapshot_expired"):
            index.list_runs(limit=1, cursor=expired, tenant_id=TENANT_ID)
    _, fresh = index.list_runs(limit=1, tenant_id=TENANT_ID)
    assert fresh.next_cursor is not None and fresh.next_cursor != old_cursor
    _, final = index.list_runs(limit=2, tenant_id=TENANT_ID, cursor=fresh.next_cursor)
    assert final.count == 2 and final.next_cursor is None
    with pytest.raises(run_index.RunIndexCursorError, match="snapshot_expired"):
        index.list_runs(limit=1, tenant_id=TENANT_ID, cursor=old_cursor)


def test_run_cursor_rejects_changed_decision_validity_generation(
    tmp_path: Path, monkeypatch
) -> None:
    store, core_runs_root, registry_ref = _store_and_registry(tmp_path)
    for marker in ("cursor-validity-a", "cursor-validity-b", "cursor-validity-c"):
        _persist_owned_run(store, core_runs_root, registry_ref, marker=marker)
    index = RunIndexService(store=store, core_runs_root=core_runs_root, refresh_ttl_seconds=60)
    _, first_page = index.list_runs(limit=1, tenant_id=TENANT_ID, cell_id=CELL_ID)
    assert first_page.next_cursor is not None

    monkeypatch.setattr(
        index._decision_validity_service,
        "current_projection_generation_ref",
        lambda: "changed-validity-generation",
    )
    with pytest.raises(run_index.RunIndexCursorError, match="snapshot_stale"):
        index.list_runs(
            limit=1,
            cursor=first_page.next_cursor,
            tenant_id=TENANT_ID,
            cell_id=CELL_ID,
        )


def test_incremental_refresh_preserves_lru_for_hot_unchanged_runs(tmp_path: Path) -> None:
    store, core_runs_root, registry_ref = _store_and_registry(tmp_path)
    for marker in ("a", "b", "c"):
        _persist_owned_run(store, core_runs_root, registry_ref, marker=marker)

    index = RunIndexService(
        store=store,
        core_runs_root=core_runs_root,
        max_cached_runs=2,
    )
    index.refresh(force=True)
    hot_run_id = "R_run_index_a"
    index.get_run(hot_run_id)
    assert hot_run_id in index._snapshot.decoded_cache

    _persist_owned_run(store, core_runs_root, registry_ref, marker="d")
    index.refresh(force=True)

    assert hot_run_id in index._snapshot.decoded_cache
    assert len(index._snapshot.decoded_cache) == 2


def test_forced_refresh_cannot_publish_an_older_run_generation(tmp_path: Path, monkeypatch) -> None:
    store, core_runs_root, registry_ref = _store_and_registry(tmp_path)
    run_id, artifact_id = _persist_owned_run(store, core_runs_root, registry_ref, marker="race")
    index = RunIndexService(store=store, core_runs_root=core_runs_root)
    index.refresh(force=True)
    record = index.get_run(run_id)
    trace_path = record.trace_path
    assert trace_path is not None

    original_refresh_index = index._refresh_index_incremental
    old_built = threading.Event()
    release_old = threading.Event()
    new_builder_started = threading.Event()

    def controlled_refresh():
        if threading.current_thread().name == "run-index-new":
            new_builder_started.set()
        result = original_refresh_index()
        if threading.current_thread().name == "run-index-old":
            old_built.set()
            if not release_old.wait(timeout=10):
                raise TimeoutError("run_index_old_refresh_release_missing")
        return result

    monkeypatch.setattr(index, "_refresh_index_incremental", controlled_refresh)

    with ThreadPoolExecutor(max_workers=2) as pool:

        def refresh_old_generation() -> None:
            threading.current_thread().name = "run-index-old"
            index.refresh(force=True)

        def refresh_new_generation() -> None:
            threading.current_thread().name = "run-index-new"
            index.refresh(force=True)

        old_refresh = pool.submit(refresh_old_generation)
        assert old_built.wait(timeout=10)

        before = trace_path.stat()
        first_record = trace_path.read_text(encoding="utf-8").splitlines()[0]
        with trace_path.open("a", encoding="utf-8") as stream:
            stream.write(first_record + "\n")
        os.utime(trace_path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))

        second_refresh_started = threading.Event()

        def start_new_refresh() -> None:
            second_refresh_started.set()
            refresh_new_generation()

        new_refresh = pool.submit(start_new_refresh)
        try:
            assert second_refresh_started.wait(timeout=10)
            builder_entered_before_release = new_builder_started.wait(timeout=0.2)
        finally:
            release_old.set()
        old_refresh.result(timeout=10)
        new_refresh.result(timeout=10)

    assert not builder_entered_before_release
    refreshed = index.get_run(run_id)
    assert refreshed.sort_mtime_ns == trace_path.stat().st_mtime_ns
    assert index.get_artifact_tenant(artifact_id) == TENANT_ID


def test_ttl_and_force_refresh_publish_complete_owner_population(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100.0
    monkeypatch.setattr(
        run_index,
        "time",
        SimpleNamespace(monotonic=lambda: now, perf_counter=time.perf_counter),
    )
    store, root, registry_ref = _store_and_registry(tmp_path)
    old_id, old_artifact = _persist_owned_run(store, root, registry_ref, marker="ttl-old")
    index = RunIndexService(store=store, core_runs_root=root, refresh_ttl_seconds=2.0)

    summaries, page = index.list_runs(tenant_id=TENANT_ID)
    assert [summary.run_id for summary in summaries] == [old_id]
    assert page.total == 1
    assert index.get_artifact_tenant(old_artifact) == TENANT_ID

    new_id, new_artifact = _persist_owned_run(store, root, registry_ref, marker="ttl-new")
    now = 101.0
    summaries, page = index.list_runs(tenant_id=TENANT_ID)
    assert [summary.run_id for summary in summaries] == [old_id]
    assert page.total == 1
    assert index.get_artifact_tenant(new_artifact) is None

    now = 102.0
    summaries, page = index.list_runs(tenant_id=TENANT_ID)
    assert {summary.run_id for summary in summaries} == {old_id, new_id}
    assert page.total == 2
    assert index.get_artifact_tenant(new_artifact) == TENANT_ID

    (root / old_id).rename(tmp_path / "detached-ttl-run")
    now = 103.0
    assert index.get_artifact_tenant(old_artifact) == TENANT_ID
    index.refresh(force=True)

    summaries, page = index.list_runs(tenant_id=TENANT_ID)
    assert [summary.run_id for summary in summaries] == [new_id]
    assert page.total == 1
    with pytest.raises(KeyError, match=old_id):
        index.get_run(old_id)
    assert index.get_artifact_tenants(old_artifact) == frozenset()
    assert index.get_artifact_tenant(new_artifact) == TENANT_ID


@pytest.mark.parametrize(
    "interruption", [RuntimeError, CancelledError], ids=["failed", "cancelled"]
)
def test_interrupted_builder_keeps_last_good_generation_for_queued_contender(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interruption: type[BaseException],
) -> None:
    store, root, registry_ref = _store_and_registry(tmp_path)
    stable_id, stable_artifact = _persist_owned_run(store, root, registry_ref, marker="stable")
    removed_id, removed_artifact = _persist_owned_run(store, root, registry_ref, marker="removed")
    index = RunIndexService(store=store, core_runs_root=root, refresh_ttl_seconds=600)
    index.refresh(force=True)
    last_good = index._snapshot
    transient_id, transient_artifact = _persist_owned_run(
        store, root, registry_ref, marker="transient"
    )

    original_rebuild = index._refresh_index_incremental
    attempts = count()
    candidate_built = threading.Event()
    release_candidate = threading.Event()
    contender_called = threading.Event()
    contender_building = threading.Event()
    release_contender = threading.Event()

    def controlled_rebuild() -> run_index._RunIndexSnapshot:
        if next(attempts) == 0:
            candidate = original_rebuild()
            assert set(candidate.entries_by_id) == {stable_id, removed_id, transient_id}
            assert candidate.artifact_tenants[transient_artifact] == frozenset({TENANT_ID})
            candidate_built.set()
            if not release_candidate.wait(timeout=10):
                raise TimeoutError("run_index_test_candidate_not_released")
            raise interruption("run_index_test_aborted_builder")

        contender_building.set()
        if not release_contender.wait(timeout=10):
            raise TimeoutError("run_index_test_contender_not_released")
        return original_rebuild()

    def refresh_contender() -> None:
        contender_called.set()
        index.refresh(force=True)

    monkeypatch.setattr(index, "_refresh_index_incremental", controlled_rebuild)

    with ThreadPoolExecutor(max_workers=2) as pool:
        leader = pool.submit(index.refresh, force=True)
        try:
            assert candidate_built.wait(timeout=10)
            (root / removed_id).rename(tmp_path / "detached-previous-run")
            (root / transient_id).rename(tmp_path / "detached-unpublished-run")
            final_id, final_artifact = _persist_owned_run(
                store, root, registry_ref, marker="replacement"
            )
            contender = pool.submit(refresh_contender)
            assert contender_called.wait(timeout=10)
            release_candidate.set()

            with pytest.raises(interruption, match="run_index_test_aborted_builder"):
                leader.result(timeout=10)
            assert contender_building.wait(timeout=10)
            assert index._snapshot is last_good
            assert set(last_good.entries_by_id) == {stable_id, removed_id}
            assert last_good.artifact_tenants[removed_artifact] == frozenset({TENANT_ID})
            assert transient_artifact not in last_good.artifact_tenants
        finally:
            release_candidate.set()
            release_contender.set()
        contender.result(timeout=10)

    fresh_store = FileSystemCAS(tmp_path / "cas", tenant_id=TENANT_ID, cell_id=CELL_ID)
    fresh = RunIndexService(store=fresh_store, core_runs_root=root, refresh_ttl_seconds=600)
    warm_summaries, warm_page = index.list_runs(tenant_id=TENANT_ID)
    fresh_summaries, fresh_page = fresh.list_runs(tenant_id=TENANT_ID)
    assert warm_summaries == fresh_summaries
    assert {summary.run_id for summary in warm_summaries} == {stable_id, final_id}
    assert warm_page == fresh_page
    assert warm_page.total == 2

    for reader in (index, fresh):
        assert reader.get_artifact_tenant(stable_artifact) == TENANT_ID
        assert reader.get_artifact_tenant(final_artifact) == TENANT_ID
        selected = reader.get_run(final_id)
        assert selected.details.tenant_id == TENANT_ID
        assert [str(ref.artifact_id) for ref in selected.details.root_artifacts] == [final_artifact]
        assert selected.trace_path is not None
        assert selected.sort_mtime_ns == selected.trace_path.stat().st_mtime_ns
        for stale_id, stale_artifact in (
            (removed_id, removed_artifact),
            (transient_id, transient_artifact),
        ):
            with pytest.raises(KeyError, match=stale_id):
                reader.get_run(stale_id)
            assert reader.get_artifact_tenants(stale_artifact) == frozenset()


def _persist_run_in_scope(
    store: FileSystemCAS,
    core_runs_root: Path,
    *,
    tenant_id: str,
    cell_id: str,
    run_id: str,
) -> None:
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        registry_ref = store.put_json(
            {"tenant_id": tenant_id, "cell_id": cell_id},
            PutOptions(
                kind="core.registry_bundle",
                media_type="application/json",
                schema=SchemaInfo(name="core.registry_bundle", version="1.0"),
            ),
            return_selected_profile=True,
        )
        root_ref = store.put_json(
            {"run_id": run_id},
            PutOptions(
                kind="test.run_index.scope_root",
                media_type="application/json",
                schema=SchemaInfo(name="test.run_index.scope_root", version="1.0"),
            ),
            return_selected_profile=True,
        )
        run = RunContext.start(
            store,
            registry_ref,
            producer=ProducerInfo(component="tests.run_index_scope", version="1.0"),
            run_dir=core_runs_root / run_id,
            run_id=run_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        run.add_output(root_ref)
        manifest_ref = run.finalize(status="completed")
        store.record_artifact_owner(
            manifest_ref.artifact_id,
            tenant_id=tenant_id,
            cell_id=cell_id,
            writer="test_run_index_generation_scope",
        )


def test_tenant_and_cell_filters_apply_before_run_pagination(tmp_path: Path) -> None:
    cas_root = tmp_path / "cas"
    core_runs_root = tmp_path / "runs"
    core_runs_root.mkdir()
    store = FileSystemCAS(cas_root).with_ambient_ownership_enforcement()
    other_tenant = "tenant-run-index-other"
    other_cell = "cell-run-index-other"
    expected_ids = {"R_scope_a_cell_a_1", "R_scope_a_cell_a_2"}
    for run_id, tenant_id, cell_id in (
        ("R_scope_a_cell_a_1", TENANT_ID, CELL_ID),
        ("R_scope_a_cell_b_1", TENANT_ID, other_cell),
        ("R_scope_b_cell_a_1", other_tenant, CELL_ID),
        ("R_scope_a_cell_a_2", TENANT_ID, CELL_ID),
        ("R_scope_a_cell_b_2", TENANT_ID, other_cell),
    ):
        _persist_run_in_scope(
            store,
            core_runs_root,
            tenant_id=tenant_id,
            cell_id=cell_id,
            run_id=run_id,
        )

    index = RunIndexService(
        store=FileSystemCAS(cas_root),
        core_runs_root=core_runs_root,
        refresh_ttl_seconds=600,
    )
    summaries, page = index.list_runs(tenant_id=TENANT_ID, cell_id=CELL_ID, limit=1)
    assert page.total == len(expected_ids)
    assert page.count == 1
    observed_ids = {summary.run_id for summary in summaries}
    cursor = page.next_cursor
    while cursor is not None:
        summaries, next_page = index.list_runs(
            tenant_id=TENANT_ID,
            cell_id=CELL_ID,
            limit=1,
            cursor=cursor,
        )
        assert next_page.total == len(expected_ids)
        observed_ids.update(summary.run_id for summary in summaries)
        cursor = next_page.next_cursor
    assert observed_ids == expected_ids

    same_cell_other_tenant, other_tenant_page = index.list_runs(
        tenant_id=other_tenant,
        cell_id=CELL_ID,
    )
    assert {summary.run_id for summary in same_cell_other_tenant} == {"R_scope_b_cell_a_1"}
    assert other_tenant_page.total == 1
    other_cell_summaries, other_cell_page = index.list_runs(
        tenant_id=TENANT_ID,
        cell_id=other_cell,
    )
    assert {summary.run_id for summary in other_cell_summaries} == {
        "R_scope_a_cell_b_1",
        "R_scope_a_cell_b_2",
    }
    assert other_cell_page.total == 2


def test_output_job_ids_resolve_exact_persisted_outputs_in_scope(tmp_path: Path) -> None:
    cas_root = tmp_path / "cas"
    core_runs_root = tmp_path / "runs"
    core_runs_root.mkdir()
    base_store = FileSystemCAS(cas_root)
    other_tenant = "tenant-run-index-other-output"
    other_cell = "cell-run-index-other-output"
    main_store = base_store.for_tenant(TENANT_ID, cell_id=CELL_ID)
    other_tenant_store = base_store.for_tenant(other_tenant, cell_id=CELL_ID)
    other_cell_store = base_store.for_tenant(TENANT_ID, cell_id=other_cell)

    def publish_registry(store: FileSystemCAS, *, tenant_id: str, cell_id: str) -> ArtifactRef:
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            return store.put_json(
                {"registry": {}},
                PutOptions(
                    kind="core.registry_bundle",
                    media_type="application/json",
                    schema=SchemaInfo(name="core.registry_bundle", version="1.0"),
                ),
                return_selected_profile=True,
            )

    def publish_output(
        store: FileSystemCAS, *, component: str, tenant_id: str, cell_id: str
    ) -> ArtifactRef:
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            return store.put_json(
                {"marker": "shared-job-output"},
                PutOptions(
                    kind="test.run_index.job_output",
                    media_type="application/json",
                    schema=SchemaInfo(name="test.run_index.job_output", version="1.0"),
                    producer=ProducerInfo(component=component, version="1.0"),
                ),
                return_selected_profile=True,
            )

    main_registry_ref = publish_registry(main_store, tenant_id=TENANT_ID, cell_id=CELL_ID)
    other_tenant_registry_ref = publish_registry(
        other_tenant_store,
        tenant_id=other_tenant,
        cell_id=CELL_ID,
    )
    other_cell_registry_ref = publish_registry(
        other_cell_store,
        tenant_id=TENANT_ID,
        cell_id=other_cell,
    )
    selected_ref = publish_output(
        main_store,
        component="tests.run_index.job_output.selected",
        tenant_id=TENANT_ID,
        cell_id=CELL_ID,
    )
    sibling_profile_ref = publish_output(
        main_store,
        component="tests.run_index.job_output.sibling",
        tenant_id=TENANT_ID,
        cell_id=CELL_ID,
    )
    other_tenant_ref = publish_output(
        other_tenant_store,
        component="tests.run_index.job_output.other_tenant",
        tenant_id=other_tenant,
        cell_id=CELL_ID,
    )
    other_cell_ref = publish_output(
        other_cell_store,
        component="tests.run_index.job_output.other_cell",
        tenant_id=TENANT_ID,
        cell_id=other_cell,
    )
    assert selected_ref.artifact_id == sibling_profile_ref.artifact_id
    assert selected_ref.artifact_id == other_tenant_ref.artifact_id
    assert selected_ref.artifact_id == other_cell_ref.artifact_id
    assert selected_ref.manifest_profile_sha256 != sibling_profile_ref.manifest_profile_sha256
    assert selected_ref.manifest_profile_sha256 != other_tenant_ref.manifest_profile_sha256
    assert selected_ref.manifest_profile_sha256 != other_cell_ref.manifest_profile_sha256
    for store, refs in (
        (main_store, (main_registry_ref, selected_ref, sibling_profile_ref)),
        (other_tenant_store, (other_tenant_registry_ref, other_tenant_ref)),
        (other_cell_store, (other_cell_registry_ref, other_cell_ref)),
    ):
        for ref in refs:
            assert store.verify(ref).ok

    for run_id, job_id, outputs, inputs in (
        ("R_job_output_alpha", "job-output-alpha", (selected_ref,), ()),
        ("R_job_output_beta", "job-output-beta", (selected_ref,), ()),
        ("R_job_output_sibling", "job-output-sibling", (sibling_profile_ref,), ()),
        ("R_job_output_input_only", "job-output-input-only", (), (selected_ref,)),
        ("R_job_output_legacy", None, (selected_ref,), ()),
    ):
        _persist_control_job_run(
            main_store,
            core_runs_root,
            main_registry_ref,
            run_id=run_id,
            control_job_id=job_id,
            outputs=outputs,
            inputs=inputs,
            tenant_id=TENANT_ID,
            cell_id=CELL_ID,
        )
    _persist_control_job_run(
        other_tenant_store,
        core_runs_root,
        other_tenant_registry_ref,
        run_id="R_job_output_other_tenant",
        control_job_id="job-output-other-tenant",
        outputs=(other_tenant_ref,),
        tenant_id=other_tenant,
        cell_id=CELL_ID,
    )
    _persist_control_job_run(
        other_cell_store,
        core_runs_root,
        other_cell_registry_ref,
        run_id="R_job_output_other_cell",
        control_job_id="job-output-other-cell",
        outputs=(other_cell_ref,),
        tenant_id=TENANT_ID,
        cell_id=other_cell,
    )

    # Match the runtime's complete catalogue reader. Selected results are
    # filtered to the caller's tenant and cell, independently of the ambient user.
    index_store = guard_runtime_cas(FileSystemCAS(cas_root))
    index = RunIndexService(store=index_store, core_runs_root=core_runs_root)
    first = index.get_run_metadata("R_job_output_alpha")
    assert first.details.control_job_id == "job-output-alpha", first.details
    assert first.details.root_artifacts == [selected_ref]
    assert index.output_job_ids(selected_ref, tenant_id=TENANT_ID, cell_id=CELL_ID) == (
        "job-output-alpha",
        "job-output-beta",
    )
    assert index.output_job_ids(sibling_profile_ref, tenant_id=TENANT_ID, cell_id=CELL_ID) == (
        "job-output-sibling",
    )
    assert index.output_job_ids(
        other_tenant_ref,
        tenant_id=other_tenant,
        cell_id=CELL_ID,
    ) == ("job-output-other-tenant",)
    assert index.output_job_ids(
        other_cell_ref,
        tenant_id=TENANT_ID,
        cell_id=other_cell,
    ) == ("job-output-other-cell",)
    assert (
        index.output_job_ids(
            other_tenant_ref,
            tenant_id=TENANT_ID,
            cell_id=CELL_ID,
        )
        == ()
    )
    assert (
        index.output_job_ids(
            other_cell_ref,
            tenant_id=TENANT_ID,
            cell_id=CELL_ID,
        )
        == ()
    )
    assert index.get_run("R_job_output_legacy").details.control_job_id is None
