from __future__ import annotations

import json
import multiprocessing
import threading
import time
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.ir import TypedFailureCard
from polisyos.scientist.methods.search.lessons import (
    LessonCard,
    LessonKind,
    LessonQuery,
    LessonRegistry,
    LessonTrustLevel,
    lesson_from_failure_card,
    load_lesson_card,
    persist_lesson_card,
)
from polisyos.scientist.methods.search.transfer_context import (
    TransferContext,
    TransferScopeRefusalReason,
    TransferScopeRefusedError,
    TransferTenantScopeStatus,
    resolve_transfer_context,
)


def _make_registry(tmp_path):
    store = FileSystemCAS(tmp_path / ".polisyos")
    registry = LessonRegistry(root=tmp_path / "search_registry" / "lessons", store=store)
    return store, registry


def _record_shared_lesson_from_process(
    registry_root: str,
    cas_root: str,
    lesson_id: str,
    start: Any,
    results: Any,
) -> None:
    """Race two independent registry instances after the same empty read."""
    original_index_snapshot = LessonRegistry.index_snapshot

    def delayed_index_snapshot(self, *, context=None):
        snapshot = original_index_snapshot(self, context=context)
        if context is not None:
            time.sleep(0.2)
        return snapshot

    LessonRegistry.index_snapshot = delayed_index_snapshot
    store = FileSystemCAS(Path(cas_root))
    registry = LessonRegistry(root=Path(registry_root), store=store)
    context = TransferContext(
        task_family="policy",
        domain="shared_namespace",
        run_id=f"run-{lesson_id}",
        tenant_hash="shared-tenant",
        tenant_scope_status=TransferTenantScopeStatus.AUTHENTICATED,
        timestamp=datetime.now(UTC),
    )
    card = LessonCard(
        lesson_id=lesson_id,
        kind=LessonKind.OPPORTUNITY,
        summary=f"Concurrent lesson {lesson_id}.",
        failure_type="concurrent_registry_write",
        stage_name="registry_test",
        fidelity_level=1,
        candidate_hash=lesson_id,
        source_run_id=f"run-{lesson_id}",
    )
    start.wait(timeout=10)
    registry.record_local(card, context=context)
    results.put((lesson_id, "recorded"))


def _record_with_inherited_lesson_registry(
    registry: LessonRegistry,
    card: LessonCard,
    context: TransferContext,
    started: Any,
    completed: Any,
) -> None:
    """Write through the inherited registry after a fork-safe lock handoff."""
    started.set()
    registry.record_local(card, context=context)
    completed.set()


def _record_once_with_inherited_lesson_registry(
    registry: LessonRegistry,
    card: LessonCard,
    context: TransferContext,
    started: Any,
    completed: Any,
    results: Any,
) -> None:
    """Retry one lesson ID through an inherited registry after a fork."""
    started.set()
    retry = card.model_copy(
        update={
            "created_at": card.created_at + timedelta(seconds=5),
            "source_run_id": "run-fork-retry",
            "confidence": 0.4,
            "metadata": {"retry": 1},
        }
    )
    resolved_context = resolve_transfer_context(transfer_context=context)
    retry_ref = persist_lesson_card(
        registry._store,
        registry._normalize_card(retry, resolved_context=resolved_context),
        return_selected_profile=True,
    )
    ref, created = registry.record_local_once(
        retry,
        context=context,
        required_insert_ref=retry_ref,
    )
    returned_ref_verified = registry._store.verify(ref).ok
    results.put(
        (created, ref.model_dump_json(), retry_ref.model_dump_json(), returned_ref_verified)
    )
    completed.set()


def test_lesson_registry_dedupes_and_tracks_occurrences(tmp_path) -> None:
    _, registry = _make_registry(tmp_path)
    card = LessonCard(
        kind=LessonKind.FAILURE,
        summary="Budget envelope violated.",
        failure_type="budget_violation",
        stage_name="funnel_L1_heuristic",
        fidelity_level=1,
        candidate_hash="abc123",
        source_run_id="run-1",
        tags=["budget", "tax_reform"],
    )

    registry.record(card)
    registry.record(card.model_copy(update={"lesson_id": "second"}))

    snapshot = registry.index_snapshot()
    assert len(snapshot.entries) == 1
    assert snapshot.entries[0].occurrence_count == 2
    assert registry.snapshot_ref() is not None

    results = registry.query(LessonQuery(tags=["budget"], limit=5))
    assert len(results) == 1
    assert results[0].failure_type == "budget_violation"


def test_lesson_registry_record_local_once_preserves_selected_card(tmp_path, monkeypatch) -> None:
    store, registry = _make_registry(tmp_path)
    context = TransferContext(
        task_family="policy",
        domain="once_namespace",
        run_id="run-once-original",
        tenant_hash="once-tenant",
        tenant_scope_status=TransferTenantScopeStatus.AUTHENTICATED,
        timestamp=datetime.now(UTC),
    )
    card = LessonCard(
        lesson_id="lesson-once",
        kind=LessonKind.OPPORTUNITY,
        summary="Keep the first selected lesson occurrence.",
        failure_type="once_only_observation",
        stage_name="registry_test",
        fidelity_level=1,
        candidate_hash="once-candidate",
        source_run_id="run-once-original",
        created_at=datetime.now(UTC),
        tags=["once"],
        metadata={"attempt": 1},
    )

    resolved_context = resolve_transfer_context(transfer_context=context)
    required_insert_ref = persist_lesson_card(
        store,
        registry._normalize_card(card, resolved_context=resolved_context),
        return_selected_profile=True,
    )
    verify_calls: list[ArtifactRef | str] = []
    original_verify = store.verify

    def observe_verify(ref: ArtifactRef | str):
        verify_calls.append(ref)
        return original_verify(ref)

    monkeypatch.setattr(store, "verify", observe_verify)
    original_ref, created = registry.record_local_once(
        card,
        context=context,
        required_insert_ref=required_insert_ref,
    )
    assert created is True
    assert original_ref == required_insert_ref
    assert verify_calls == [required_insert_ref]
    index_path = registry._index_path_for_context(resolved_context)
    index_bytes = index_path.read_bytes()

    retry = card.model_copy(
        update={
            "created_at": card.created_at + timedelta(minutes=5),
            "source_run_id": "run-once-retry",
            "confidence": 0.4,
            "metadata": {"attempt": 2},
        }
    )
    retry_insert_ref = persist_lesson_card(
        store,
        registry._normalize_card(retry, resolved_context=resolved_context),
        return_selected_profile=True,
    )
    assert retry_insert_ref != original_ref
    retry_ref, retry_created = registry.record_local_once(
        retry,
        context=context,
        required_insert_ref=retry_insert_ref,
    )
    assert retry_ref == original_ref
    assert retry_created is False
    assert verify_calls == [required_insert_ref]
    assert index_path.read_bytes() == index_bytes
    assert store.verify(retry_ref).ok
    assert verify_calls == [required_insert_ref, original_ref]

    entry = registry.index_snapshot(context=context).entries[0]
    assert entry.lesson_id == card.lesson_id
    assert entry.occurrence_count == 1
    assert entry.card_refs == [original_ref]
    stored = load_lesson_card(store, original_ref)
    assert stored.source_run_id == card.source_run_id
    assert stored.created_at == card.created_at
    assert stored.confidence == card.confidence
    assert stored.metadata == card.metadata

    with pytest.raises(ValueError, match="lesson_record_once_normalized_signature_collision"):
        registry.record_local_once(
            card.model_copy(update={"lesson_id": "unrelated-same-signature"}),
            context=context,
        )
    with pytest.raises(ValueError, match="lesson_record_once_lesson_id_signature_mismatch"):
        registry.record_local_once(
            card.model_copy(update={"summary": "Different content under the same ID."}),
            context=context,
        )
    assert index_path.read_bytes() == index_bytes


def test_lesson_registry_record_local_once_requires_verified_exact_insert_ref(
    tmp_path,
    monkeypatch,
) -> None:
    store, _ = _make_registry(tmp_path)
    registry = LessonRegistry(root=tmp_path / "selected-registry" / "lessons", store=store)
    context = TransferContext(
        task_family="policy",
        domain="once_preflight_namespace",
        run_id="run-once-preflight",
        tenant_hash="once-preflight-tenant",
        tenant_scope_status=TransferTenantScopeStatus.AUTHENTICATED,
        timestamp=datetime.now(UTC),
    )
    resolved_context = resolve_transfer_context(transfer_context=context)
    card = LessonCard(
        lesson_id="lesson-once-preflight",
        kind=LessonKind.OPPORTUNITY,
        summary="Require the selected CAS body before index admission.",
        failure_type="once_preflight_observation",
        stage_name="registry_test",
        fidelity_level=1,
        candidate_hash="once-preflight-candidate",
        source_run_id="run-once-preflight",
    )
    index_path = registry._index_path_for_context(resolved_context)

    with pytest.raises(ValueError, match="lesson_record_once_required_insert_ref_missing"):
        registry.record_local_once(card, context=context)
    assert not index_path.exists()

    foreign_store = FileSystemCAS(tmp_path / "foreign-cas")
    foreign_ref = persist_lesson_card(
        foreign_store,
        registry._normalize_card(card, resolved_context=resolved_context),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="lesson_record_once_required_insert_ref_not_verified"):
        registry.record_local_once(card, context=context, required_insert_ref=foreign_ref)
    assert not index_path.exists()

    unprofiled_ref = persist_lesson_card(
        store,
        registry._normalize_card(card, resolved_context=resolved_context),
    )
    assert unprofiled_ref.manifest_profile_sha256 is None
    with pytest.raises(ValueError, match="lesson_record_once_required_insert_ref_invalid"):
        registry.record_local_once(card, context=context, required_insert_ref=unprofiled_ref)
    assert not index_path.exists()

    conflicting_card = card.model_copy(
        update={"summary": "A distinct body using the same requested lesson ID."}
    )
    conflicting_ref = persist_lesson_card(
        store,
        registry._normalize_card(conflicting_card, resolved_context=resolved_context),
        return_selected_profile=True,
    )
    verify_calls: list[ArtifactRef | str] = []
    original_verify = store.verify

    def observe_verify(ref: ArtifactRef | str):
        verify_calls.append(ref)
        return original_verify(ref)

    monkeypatch.setattr(store, "verify", observe_verify)
    with pytest.raises(ValueError, match="lesson_record_once_insert_ref_mismatch"):
        registry.record_local_once(card, context=context, required_insert_ref=conflicting_ref)
    assert verify_calls == [conflicting_ref]
    assert not index_path.exists()


def test_lesson_registry_record_local_once_withholds_invalidated_or_duplicated_id(
    tmp_path,
) -> None:
    store, registry = _make_registry(tmp_path)
    context = TransferContext(
        task_family="policy",
        domain="once_invalidation_namespace",
        run_id="run-once-invalidation",
        tenant_hash="once-invalidation-tenant",
        tenant_scope_status=TransferTenantScopeStatus.AUTHENTICATED,
        timestamp=datetime.now(UTC),
    )
    card = LessonCard(
        lesson_id="lesson-once-invalidated",
        kind=LessonKind.OPPORTUNITY,
        summary="Do not restore an invalidated lesson ID.",
        failure_type="once_only_invalidation",
        stage_name="registry_test",
        fidelity_level=1,
        candidate_hash="once-invalidated-candidate",
        source_run_id="run-once-invalidation",
    )
    resolved_context = resolve_transfer_context(transfer_context=context)
    required_insert_ref = persist_lesson_card(
        store,
        registry._normalize_card(card, resolved_context=resolved_context),
        return_selected_profile=True,
    )
    registry.record_local_once(
        card,
        context=context,
        required_insert_ref=required_insert_ref,
    )
    assert registry.invalidate(card.lesson_id, "selected owner invalidated this lesson")
    index_path = registry._index_path_for_context(resolved_context)
    invalidated_bytes = index_path.read_bytes()
    with pytest.raises(ValueError, match="lesson_record_once_lesson_id_invalidated"):
        registry.record_local_once(card, context=context)
    assert index_path.read_bytes() == invalidated_bytes

    snapshot = registry.index_snapshot(context=context)
    snapshot.entries.append(snapshot.entries[0].model_copy(deep=True))
    registry._persist_index(snapshot, context=resolved_context)
    with pytest.raises(ValueError, match="lesson_record_once_duplicate_lesson_id"):
        registry.record_local_once(card, context=context)


def test_lesson_registry_serializes_cross_process_index_updates(tmp_path, monkeypatch) -> None:
    process_context = multiprocessing.get_context("spawn")
    start = process_context.Barrier(2)
    results = process_context.Queue()
    registry_root = tmp_path / "shared-search-registry" / "lessons"
    cas_root = tmp_path / "shared-cas"
    processes = [
        process_context.Process(
            target=_record_shared_lesson_from_process,
            args=(str(registry_root), str(cas_root), f"lesson-{index}", start, results),
        )
        for index in range(2)
    ]

    # Pytest imports this module as `search.test_lessons`; make that namespace
    # importable to the spawned child that deserializes the top-level target.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=20)
    try:
        assert all(not process.is_alive() for process in processes)
        assert [process.exitcode for process in processes] == [0, 0]
        assert {results.get(timeout=2) for _ in processes} == {
            ("lesson-0", "recorded"),
            ("lesson-1", "recorded"),
        }
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=2)

    registry = LessonRegistry(root=registry_root, store=FileSystemCAS(cas_root))
    context = TransferContext(
        task_family="policy",
        domain="shared_namespace",
        run_id="fresh-reader",
        tenant_hash="shared-tenant",
        tenant_scope_status=TransferTenantScopeStatus.AUTHENTICATED,
        timestamp=datetime.now(UTC),
    )
    assert {entry.lesson_id for entry in registry.index_snapshot(context=context).entries} == {
        "lesson-0",
        "lesson-1",
    }


def test_lesson_registry_locks_output_parent_for_symlinked_index(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "shared-cas")
    context = TransferContext(
        task_family="policy",
        domain="symlink_namespace",
        run_id="symlink-source-run",
        tenant_hash="symlink-tenant",
        timestamp=datetime.now(UTC),
    )
    source_registry = LessonRegistry(
        root=tmp_path / "source-registry" / "lessons",
        store=store,
    )
    source_registry.record_local(
        LessonCard(
            lesson_id="symlink-seed",
            kind=LessonKind.OPPORTUNITY,
            summary="Seed the selected index before linking it.",
            failure_type="symlink_registry_seed",
            stage_name="registry_test",
            fidelity_level=1,
            candidate_hash="symlink-seed",
            source_run_id="symlink-source-run",
        ),
        context=context,
    )
    source_index = source_registry._index_path_for_context(context)
    source_bytes = source_index.read_bytes()
    assert (source_index.parent / ".index-write.lock").is_file()

    output_registry = LessonRegistry(
        root=tmp_path / "output-registry" / "lessons",
        store=store,
    )
    output_index = output_registry._index_path_for_context(context)
    output_index.parent.mkdir(parents=True, exist_ok=True)
    output_index.symlink_to(source_index)
    output_lock = output_index.parent / ".index-write.lock"
    assert not output_lock.exists()

    output_registry.record_local(
        LessonCard(
            lesson_id="symlink-output",
            kind=LessonKind.OPPORTUNITY,
            summary="Append through a symlinked selected index.",
            failure_type="symlink_registry_output",
            stage_name="registry_test",
            fidelity_level=1,
            candidate_hash="symlink-output",
            source_run_id="symlink-output-run",
        ),
        context=context,
    )

    assert output_lock.is_file()
    assert output_index.is_file()
    assert not output_index.is_symlink()
    assert source_index.read_bytes() == source_bytes
    assert {
        entry.lesson_id for entry in output_registry.index_snapshot(context=context).entries
    } == {
        "symlink-seed",
        "symlink-output",
    }


@pytest.mark.skipif(
    "fork" not in multiprocessing.get_all_start_methods(),
    reason="the lesson index lock's fork safety requires POSIX fork support",
)
def test_lesson_registry_resets_inherited_lock_state_after_fork(tmp_path, monkeypatch) -> None:
    store, registry = _make_registry(tmp_path)
    context = TransferContext(
        task_family="policy",
        domain="fork_namespace",
        run_id="fork-parent-run",
        tenant_hash="fork-tenant",
        timestamp=datetime.now(UTC),
    )
    parent_card = LessonCard(
        lesson_id="fork-parent",
        kind=LessonKind.OPPORTUNITY,
        summary="Parent write held while a child forks.",
        failure_type="fork_registry_write",
        stage_name="registry_test",
        fidelity_level=1,
        candidate_hash="fork-parent",
        source_run_id="fork-parent-run",
    )
    child_card = parent_card.model_copy(
        update={
            "lesson_id": "fork-child",
            "summary": "Child write follows the parent lock owner.",
            "candidate_hash": "fork-child",
            "source_run_id": "fork-child-run",
        }
    )
    parent_entered = threading.Event()
    release_parent = threading.Event()
    parent_finished = threading.Event()
    parent_errors: list[BaseException] = []
    original_record_locked = LessonRegistry._record_local_locked

    def pause_parent_write(self, card, **kwargs):
        if card.lesson_id == "fork-parent":
            parent_entered.set()
            if not release_parent.wait(timeout=10):
                raise TimeoutError("parent lesson write was not released")
        return original_record_locked(self, card, **kwargs)

    monkeypatch.setattr(LessonRegistry, "_record_local_locked", pause_parent_write)

    def record_parent() -> None:
        try:
            registry.record_local(parent_card, context=context)
        except BaseException as error:
            parent_errors.append(error)
        finally:
            parent_finished.set()

    parent_thread = threading.Thread(target=record_parent)
    parent_thread.start()
    assert parent_entered.wait(timeout=10)

    process_context = multiprocessing.get_context("fork")
    child_started = process_context.Event()
    child_finished = process_context.Event()
    child = process_context.Process(
        target=_record_with_inherited_lesson_registry,
        args=(registry, child_card, context, child_started, child_finished),
    )
    try:
        child.start()
        assert child_started.wait(timeout=10)
        assert not child_finished.wait(timeout=0.2)
    finally:
        release_parent.set()
        parent_thread.join(timeout=10)
        if child.pid is not None:
            child.join(timeout=10)
            if child.is_alive():
                child.terminate()
                child.join(timeout=2)

    assert parent_finished.is_set()
    assert parent_errors == []
    assert not parent_thread.is_alive()
    assert not child.is_alive()
    assert child.exitcode == 0
    assert child_finished.is_set()

    fresh_reader = LessonRegistry(root=registry.root, store=store)
    assert {entry.lesson_id for entry in fresh_reader.index_snapshot(context=context).entries} == {
        "fork-parent",
        "fork-child",
    }


@pytest.mark.skipif(
    "fork" not in multiprocessing.get_all_start_methods(),
    reason="the lesson index lock's fork safety requires POSIX fork support",
)
def test_lesson_registry_record_local_once_converges_after_fork(tmp_path, monkeypatch) -> None:
    store, registry = _make_registry(tmp_path)
    context = TransferContext(
        task_family="policy",
        domain="fork_once_namespace",
        run_id="fork-once-original",
        tenant_hash="fork-once-tenant",
        tenant_scope_status=TransferTenantScopeStatus.AUTHENTICATED,
        timestamp=datetime.now(UTC),
    )
    original_card = LessonCard(
        lesson_id="fork-once-lesson",
        kind=LessonKind.OPPORTUNITY,
        summary="Converge concurrent retries on one selected occurrence.",
        failure_type="fork_once_observation",
        stage_name="registry_test",
        fidelity_level=1,
        candidate_hash="fork-once-candidate",
        source_run_id="fork-once-original",
        created_at=datetime.now(UTC),
        metadata={"attempt": 1},
    )
    resolved_context = resolve_transfer_context(transfer_context=context)
    parent_insert_ref = persist_lesson_card(
        store,
        registry._normalize_card(original_card, resolved_context=resolved_context),
        return_selected_profile=True,
    )
    parent_entered = threading.Event()
    release_parent = threading.Event()
    parent_finished = threading.Event()
    parent_results: list[tuple[Any, bool]] = []
    parent_errors: list[BaseException] = []
    original_record_locked = LessonRegistry._record_local_locked

    def pause_parent_write(self, card, **kwargs):
        if card.lesson_id == original_card.lesson_id:
            parent_entered.set()
            if not release_parent.wait(timeout=10):
                raise TimeoutError("parent one-time lesson write was not released")
        return original_record_locked(self, card, **kwargs)

    monkeypatch.setattr(LessonRegistry, "_record_local_locked", pause_parent_write)

    def record_parent() -> None:
        try:
            parent_results.append(
                registry.record_local_once(
                    original_card,
                    context=context,
                    required_insert_ref=parent_insert_ref,
                )
            )
        except BaseException as error:
            parent_errors.append(error)
        finally:
            parent_finished.set()

    parent_thread = threading.Thread(target=record_parent)
    parent_thread.start()
    assert parent_entered.wait(timeout=10)

    process_context = multiprocessing.get_context("fork")
    child_started = process_context.Event()
    child_finished = process_context.Event()
    results = process_context.Queue()
    child = process_context.Process(
        target=_record_once_with_inherited_lesson_registry,
        args=(registry, original_card, context, child_started, child_finished, results),
    )
    try:
        child.start()
        assert child_started.wait(timeout=10)
        assert not child_finished.wait(timeout=0.2)
    finally:
        release_parent.set()
        parent_thread.join(timeout=10)
        if child.pid is not None:
            child.join(timeout=10)
            if child.is_alive():
                child.terminate()
                child.join(timeout=2)

    assert parent_finished.is_set()
    assert parent_errors == []
    assert not parent_thread.is_alive()
    assert not child.is_alive()
    assert child.exitcode == 0
    assert child_finished.is_set()
    assert len(parent_results) == 1
    parent_ref, parent_created = parent_results[0]
    child_created, child_ref_json, child_retry_ref_json, child_ref_verified = results.get(timeout=2)
    assert parent_created is True
    assert child_created is False
    assert child_ref_json == parent_ref.model_dump_json()
    assert child_retry_ref_json != child_ref_json
    assert child_ref_verified is True

    fresh_reader = LessonRegistry(root=registry.root, store=store)
    snapshot = fresh_reader.index_snapshot(context=context)
    assert len(snapshot.entries) == 1
    entry = snapshot.entries[0]
    assert entry.lesson_id == original_card.lesson_id
    assert entry.occurrence_count == 1
    assert entry.card_refs == [parent_ref]
    stored = load_lesson_card(store, entry.artifact_ref)
    assert stored.source_run_id == original_card.source_run_id
    assert stored.created_at == original_card.created_at
    assert stored.confidence == original_card.confidence
    assert stored.metadata == original_card.metadata


def test_persist_lesson_card_profile_selection_is_opt_in(tmp_path, monkeypatch) -> None:
    store, _ = _make_registry(tmp_path)
    card = LessonCard(
        kind=LessonKind.OPPORTUNITY,
        summary="Recheck the owner-bound lever in the current world.",
        failure_type="n4_advisory_search_cue",
        stage_name="n4_generation",
        fidelity_level=1,
        candidate_hash="selected-candidate",
        source_run_id="run-selected-card",
    )

    legacy_ref = persist_lesson_card(store, card)
    assert legacy_ref.manifest_profile_sha256 is None
    assert store.verify(legacy_ref).ok
    assert load_lesson_card(store, legacy_ref).summary == card.summary

    selected_ref = persist_lesson_card(
        store,
        card.model_copy(update={"lesson_id": "selected-profile-card"}),
        return_selected_profile=True,
    )
    assert selected_ref.manifest_profile_sha256 is not None
    assert store.verify(selected_ref).ok
    assert load_lesson_card(store, selected_ref).lesson_id == "selected-profile-card"

    alternate_ref = selected_ref.model_copy(
        update={"manifest_profile_sha256": "sha256:" + "0" * 64}
    )
    with pytest.raises(TransferScopeRefusedError):
        load_lesson_card(store, alternate_ref)

    original_put_json = store.put_json

    def drop_selected_profile(*args, **kwargs):
        kwargs["return_selected_profile"] = False
        return original_put_json(*args, **kwargs)

    monkeypatch.setattr(store, "put_json", drop_selected_profile)
    with pytest.raises(ValueError, match="lesson_card_selected_profile_missing"):
        persist_lesson_card(
            store,
            card.model_copy(update={"lesson_id": "missing-selected-profile"}),
            return_selected_profile=True,
        )


def test_lesson_registry_invalidate_and_gc(tmp_path) -> None:
    _, registry = _make_registry(tmp_path)
    old_card = LessonCard(
        kind=LessonKind.FAILURE,
        summary="Ancient lesson",
        failure_type="historic_failure",
        stage_name="funnel_L1_heuristic",
        fidelity_level=1,
        candidate_hash="old",
        source_run_id="run-old",
        created_at=datetime.now(UTC) - timedelta(days=200),
        tags=["legacy"],
    )
    registry.record(old_card)
    removed = registry.garbage_collect(ttl_days=90)
    assert removed == 1

    fresh_card = LessonCard(
        kind=LessonKind.FAILURE,
        summary="Fresh lesson",
        failure_type="transport_failure",
        stage_name="funnel_L2_causal",
        fidelity_level=2,
        candidate_hash="fresh",
        source_run_id="run-fresh",
        tags=["transport"],
    )
    registry.record(fresh_card)
    assert registry.invalidate(fresh_card.lesson_id, "contradicted") is True
    assert registry.query(LessonQuery(tags=["transport"], limit=5)) == []


def test_lesson_from_failure_card_preserves_failure_metadata() -> None:
    failure_card = TypedFailureCard(
        judge_name="L2",
        failure_type="non_identifiable",
        severity="blocker",
        description="Effect is not identifiable under the supplied graph.",
        remediation_hint="Add instruments or relax the estimand.",
    )

    lesson = lesson_from_failure_card(
        failure_card,
        candidate_hash="cand-1",
        stage_name="funnel_L2_causal",
        fidelity_level=2,
        source_run_id="run-1",
        tags=["instrumental_variable"],
    )

    assert lesson.kind == LessonKind.FAILURE
    assert lesson.failure_type == "non_identifiable"
    assert lesson.remediation_hint == "Add instruments or relax the estimand."
    assert "instrumental_variable" in lesson.tags


def test_repeated_reads_do_not_restore_confidence_without_new_evidence(tmp_path) -> None:
    _, registry = _make_registry(tmp_path)
    registry.record(
        LessonCard(
            kind=LessonKind.FAILURE,
            summary="Stale evidence must remain bounded.",
            failure_type="stale_evidence",
            stage_name="funnel_L1_heuristic",
            fidelity_level=1,
            candidate_hash="stale-candidate",
            source_run_id="run-stale",
            created_at=datetime.now(UTC) - timedelta(days=100),
            confidence=0.9,
            tags=["stale"],
        )
    )

    cold = registry.query(LessonQuery(tags=["stale"], limit=1))
    assert len(cold) == 1
    assert cold[0].trust_level == LessonTrustLevel.LOW_CONFIDENCE
    assert cold[0].confidence == 0.5

    warm_strict = registry.query(
        LessonQuery(
            tags=["stale"],
            trust_levels=[LessonTrustLevel.LOCAL],
            min_confidence=0.8,
            limit=1,
        )
    )
    assert warm_strict == []


@pytest.mark.parametrize(
    "query_fields",
    [
        pytest.param({"domain": "general", "tenant_hash": None}, id="scoped-local"),
        pytest.param({}, id="aggregated-local"),
    ],
)
def test_lesson_queries_write_daily_access_hints_without_index_cas(
    tmp_path, monkeypatch, query_fields
) -> None:
    store, registry = _make_registry(tmp_path)
    source_context = TransferContext(
        task_family="policy",
        domain="general",
        run_id="source-run",
        tenant_hash=None,
    )
    cards = [
        LessonCard(
            kind=LessonKind.FAILURE,
            summary=f"Lesson {index} for the access hint test.",
            failure_type="access_hint",
            stage_name="test",
            fidelity_level=1,
            candidate_hash=f"candidate-{index}",
            source_run_id=f"run-{index}",
            tags=["access-hint-test"],
        )
        for index in range(2)
    ]
    for card in cards:
        registry.record_local(card, context=source_context)

    index_path = registry._index_path_for_context(source_context)
    initial_snapshot_ref = registry.snapshot_ref()
    assert initial_snapshot_ref is not None
    original_index_bytes = index_path.read_bytes()

    access_writes: list[Path] = []
    write_bytes = LessonRegistry._write_bytes

    def count_access_writes(payload: bytes, *, path: Path) -> None:
        if path.parent.name == "access":
            access_writes.append(path)
        write_bytes(payload, path=path)

    monkeypatch.setattr(LessonRegistry, "_write_bytes", staticmethod(count_access_writes))

    cas_writes: list[None] = []
    put_json = store.put_json

    def count_cas_writes(*args, **kwargs):
        cas_writes.append(None)
        return put_json(*args, **kwargs)

    monkeypatch.setattr(store, "put_json", count_cas_writes)

    query = LessonQuery(tags=["access-hint-test"], limit=10, **query_fields)
    first_results = registry.query(query)
    assert {card.lesson_id for card in first_results} == {card.lesson_id for card in cards}
    expected_hint_names = {
        f"{sha256(card.lesson_id.encode('utf-8')).hexdigest()}.txt" for card in cards
    }
    assert len(access_writes) == len(cards)
    assert {path.name for path in access_writes} == expected_hint_names
    assert cas_writes == []
    assert index_path.read_bytes() == original_index_bytes

    second_results = registry.query(query)
    assert {card.lesson_id for card in second_results} == {card.lesson_id for card in cards}
    assert len(access_writes) == len(cards)
    assert cas_writes == []
    assert index_path.read_bytes() == original_index_bytes
    assert registry.snapshot_ref() == initial_snapshot_ref

    restarted = LessonRegistry(root=registry._root, store=store)
    reopened = restarted._load_index_file(index_path)
    assert all(entry.last_accessed_at is not None for entry in reopened.entries)

    restart_results = restarted.query(query)
    assert {card.lesson_id for card in restart_results} == {card.lesson_id for card in cards}
    assert len(access_writes) == len(cards)
    assert cas_writes == []
    assert index_path.read_bytes() == original_index_bytes

    stale_entry = reopened.entries[0]
    stale_hint = restarted._access_path(index_path, stale_entry.lesson_id)
    stale_hint.write_text(
        (datetime.now(UTC) - timedelta(days=2)).isoformat(),
        encoding="utf-8",
    )
    restarted.query(query)
    assert len(access_writes) == len(cards) + 1
    assert access_writes[-1] == stale_hint
    assert cas_writes == []
    assert index_path.read_bytes() == original_index_bytes


def test_gc_uses_evidence_age_for_trust_after_recent_access_and_restart(tmp_path) -> None:
    store, registry = _make_registry(tmp_path)
    as_of = datetime.now(UTC)
    context = TransferContext(
        task_family="policy",
        domain="general",
        run_id="source-run",
        tenant_hash=None,
    )
    source_card = LessonCard(
        kind=LessonKind.FAILURE,
        summary="Recent use cannot renew old evidence trust.",
        failure_type="stale_evidence",
        stage_name="test",
        fidelity_level=1,
        candidate_hash="old-evidence",
        source_run_id="source-run",
        created_at=as_of - timedelta(days=200),
        confidence=0.9,
        tags=["gc-evidence-clock"],
    )
    card_ref = registry.record_local(source_card, context=context)
    index_path = registry._index_path_for_context(context)
    stored_before = load_lesson_card(store, card_ref)
    query = LessonQuery(
        task_family="policy",
        domain="general",
        tenant_hash=None,
        tags=["gc-evidence-clock"],
        limit=1,
        as_of=as_of,
    )

    cold = registry.query(query)
    assert len(cold) == 1
    assert cold[0].trust_level == LessonTrustLevel.LOW_CONFIDENCE
    assert cold[0].confidence == 0.5
    access_hint = registry._access_path(index_path, source_card.lesson_id)
    assert access_hint.is_file()
    access_bytes = access_hint.read_bytes()
    index_bytes = index_path.read_bytes()
    snapshot_ref = registry.snapshot_ref()
    pattern = registry.top_patterns(limit=1, context=context)[0]
    assert pattern.trust_level is LessonTrustLevel.LOW_CONFIDENCE
    pattern = registry.top_patterns(limit=1, context=context, as_of=as_of)[0]
    assert pattern.artifact_ref == card_ref
    assert pattern.confidence == 0.5
    assert pattern.historical_confidence == 0.9
    assert pattern.historical_trust_level is LessonTrustLevel.LOCAL
    assert pattern.grade_basis == "current_effective"
    assert pattern.effective_as_of == as_of
    assert pattern.evidence_anchor == source_card.created_at
    assert access_hint.read_bytes() == access_bytes
    assert index_path.read_bytes() == index_bytes
    assert registry.snapshot_ref() == snapshot_ref

    removed = registry.garbage_collect(ttl_days=90)
    assert removed == 0

    after_gc = registry.index_snapshot(context=context).entries[0]
    assert after_gc.last_accessed_at is not None
    assert after_gc.last_seen == source_card.created_at
    assert after_gc.artifact_ref == card_ref
    assert after_gc.trust_level == LessonTrustLevel.LOW_CONFIDENCE
    pattern = registry.top_patterns(limit=1, context=context)[0]
    assert pattern.trust_level == LessonTrustLevel.LOW_CONFIDENCE
    assert pattern.last_seen == source_card.created_at
    assert pattern.historical_confidence == 0.9
    assert pattern.historical_trust_level is LessonTrustLevel.LOCAL

    restarted = LessonRegistry(root=registry._root, store=FileSystemCAS(tmp_path / ".polisyos"))
    restarted_pattern = restarted.top_patterns(limit=1, context=context, as_of=as_of)[0]
    assert restarted_pattern == registry.top_patterns(limit=1, context=context, as_of=as_of)[0]
    assert restarted_pattern.evidence_anchor == source_card.created_at
    warm = restarted.query(query)
    assert len(warm) == 1
    assert warm[0].trust_level == LessonTrustLevel.LOW_CONFIDENCE
    assert warm[0].confidence == 0.5
    stored_after = load_lesson_card(store, card_ref)
    assert stored_after.model_dump(mode="json") == stored_before.model_dump(mode="json")


def test_corrupt_access_hint_does_not_change_evidence_age_or_trust(tmp_path) -> None:
    store, registry = _make_registry(tmp_path)
    context = TransferContext(
        task_family="policy",
        domain="general",
        run_id="source-run",
        tenant_hash=None,
    )
    source_card = LessonCard(
        kind=LessonKind.FAILURE,
        summary="Old evidence remains old after access.",
        failure_type="stale_evidence",
        stage_name="test",
        fidelity_level=1,
        candidate_hash="stale-candidate",
        source_run_id="source-run",
        created_at=datetime.now(UTC) - timedelta(days=100),
        confidence=0.9,
        tags=["stale-access"],
    )
    card_ref = registry.record_local(source_card, context=context)
    index_path = registry._index_path_for_context(context)
    original_snapshot = registry._load_index_file(index_path)
    original_entry = original_snapshot.entries[0]
    stored_before = load_lesson_card(store, card_ref)

    hint_path = registry._access_path(index_path, source_card.lesson_id)
    hint_path.parent.mkdir(parents=True, exist_ok=True)
    hint_path.write_text("not-a-timestamp", encoding="utf-8")

    restarted = LessonRegistry(root=registry._root, store=store)
    loaded_before_query = restarted.index_snapshot(context=context)
    loaded_entry = loaded_before_query.entries[0]
    assert loaded_entry.last_accessed_at is None
    assert loaded_entry.artifact_ref == original_entry.artifact_ref
    assert loaded_entry.last_seen == original_entry.last_seen

    result = restarted.query(
        LessonQuery(
            task_family="policy",
            domain="general",
            tenant_hash=None,
            tags=["stale-access"],
            limit=1,
        )
    )
    assert len(result) == 1
    assert result[0].lesson_id == source_card.lesson_id
    assert result[0].created_at == source_card.created_at
    assert result[0].source_run_id == source_card.source_run_id
    assert result[0].trust_level == LessonTrustLevel.LOW_CONFIDENCE
    assert result[0].confidence == 0.5

    loaded_after_query = restarted.index_snapshot(context=context)
    queried_entry = loaded_after_query.entries[0]
    assert queried_entry.last_accessed_at is not None
    assert queried_entry.artifact_ref == original_entry.artifact_ref
    assert queried_entry.last_seen == original_entry.last_seen
    assert queried_entry.origin_run_id == original_entry.origin_run_id
    assert queried_entry.origin_domain == original_entry.origin_domain
    stored_after = load_lesson_card(store, card_ref)
    assert stored_after.model_dump(mode="json") == stored_before.model_dump(mode="json")

    strict_warm_query = restarted.query(
        LessonQuery(
            task_family="policy",
            domain="general",
            tenant_hash=None,
            tags=["stale-access"],
            trust_levels=[LessonTrustLevel.LOCAL],
            min_confidence=0.8,
            limit=1,
        )
    )
    assert strict_warm_query == []


def test_lesson_index_local_json_round_trips_required_nullable_source_scope(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    root = tmp_path / "search_registry" / "lessons"
    source = TransferContext(
        task_family="policy",
        domain="fiscal",
        run_id="source-run",
        tenant_hash=None,
    )
    registry = LessonRegistry(root=root, store=store)
    registry.record_local(
        LessonCard(
            kind=LessonKind.FAILURE,
            summary="Unscoped source scope remains explicit.",
            failure_type="scope_round_trip",
            stage_name="test",
            fidelity_level=1,
            candidate_hash="round-trip",
            source_run_id="source-run",
        ),
        context=source,
    )

    index_path = registry._index_path_for_context(source)
    persisted_scope = json.loads(index_path.read_text(encoding="utf-8"))["source_scope"]
    assert persisted_scope["tenant_kind"] == "unscoped"
    assert "tenant_hash" in persisted_scope
    assert persisted_scope["tenant_hash"] is None

    fresh_registry = LessonRegistry(root=root, store=store)
    reopened = fresh_registry.index_snapshot(context=source)
    assert reopened.source_scope is not None
    assert reopened.source_scope.tenant_hash is None
    assert [entry.failure_type for entry in reopened.entries] == ["scope_round_trip"]


def test_lesson_index_local_json_keeps_scoped_source_scope(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    root = tmp_path / "search_registry" / "lessons"
    source = TransferContext(
        task_family="policy",
        domain="fiscal",
        run_id="source-run",
        tenant_hash="tenant-a",
    )
    registry = LessonRegistry(root=root, store=store)
    registry.record_local(
        LessonCard(
            kind=LessonKind.FAILURE,
            summary="Scoped source scope remains bound.",
            failure_type="scope_round_trip",
            stage_name="test",
            fidelity_level=1,
            candidate_hash="round-trip",
            source_run_id="source-run",
        ),
        context=source,
    )

    fresh_registry = LessonRegistry(root=root, store=store)
    reopened = fresh_registry.index_snapshot(context=source)
    assert reopened.source_scope is not None
    assert reopened.source_scope.tenant_kind == "tenant"
    assert reopened.source_scope.tenant_hash == "tenant-a"


def test_lesson_index_local_json_rejects_restored_null_omission(tmp_path, monkeypatch) -> None:
    store = FileSystemCAS(tmp_path / ".polisyos")
    root = tmp_path / "search_registry" / "lessons"
    source = TransferContext(
        task_family="policy",
        domain="fiscal",
        run_id="source-run",
        tenant_hash=None,
    )
    registry = LessonRegistry(root=root, store=store)

    def write_without_required_null(snapshot, *, path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            snapshot.model_dump_json(indent=2, exclude_none=True),
            encoding="utf-8",
        )

    monkeypatch.setattr(
        LessonRegistry,
        "_write_index_file",
        staticmethod(write_without_required_null),
    )
    registry.record_local(
        LessonCard(
            kind=LessonKind.FAILURE,
            summary="Restoring null omission loses required scope binding.",
            failure_type="scope_round_trip",
            stage_name="test",
            fidelity_level=1,
            candidate_hash="round-trip",
            source_run_id="source-run",
        ),
        context=source,
    )

    fresh_registry = LessonRegistry(root=root, store=store)
    with pytest.raises(TransferScopeRefusedError) as captured:
        fresh_registry.index_snapshot(context=source)
    assert captured.value.refusals[0].reason is TransferScopeRefusalReason.INVALID_SOURCE_BODY
