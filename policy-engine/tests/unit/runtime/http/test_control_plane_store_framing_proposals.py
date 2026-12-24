"""Framing proposals reserve, compare and commit through one durable store transaction."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest

import polisyos.runtime.http.services.control_plane_store as store_module
from polisyos.core.artifacts import ArtifactID, ArtifactRef
from polisyos.runtime.http.services.control_plane_store import ControlPlaneStore


def _store(path: Path) -> ControlPlaneStore:
    return ControlPlaneStore(backend="sqlite", sqlite_path=path)


def _scope(**overrides: str) -> dict[str, str]:
    return {
        "tenant_id": overrides.get("tenant_id", "tenant-a"),
        "cell_id": overrides.get("cell_id", "cell-a"),
        "actor_subject": overrides.get("actor_subject", "actor-a"),
        "case_id": overrides.get("case_id", "case-a"),
    }


def _ref(content: str, manifest: str) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=ArtifactID.from_sha256_hex(content * 64),
        kind="runtime.problem_framing.revision",
        media_type="application/json",
        manifest_profile_sha256=f"sha256:{manifest * 64}",
    )


def _reserve(
    store: ControlPlaneStore,
    *,
    request_key: str,
    request_digest: str = "a" * 64,
    previous_revision_ref: ArtifactRef | None = None,
    **scope_overrides: str,
):
    return store.reserve_framing_proposal(
        **_scope(**scope_overrides),
        previous_revision_ref=previous_revision_ref,
        request_key=request_key,
        request_digest=f"sha256:{request_digest}",
    )


def test_framing_proposal_has_one_writer_and_replays_exact_ref_after_head_advances(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path / "control.sqlite3")

    first_lease = _reserve(store, request_key="request-1")
    assert first_lease.status == "lease_acquired"
    assert first_lease.lease_token is not None
    assert store.get_framing_proposal_head(**_scope()) is None
    assert _reserve(store, request_key="request-1").reason == ("proposal_reservation_in_progress")
    assert _reserve(store, request_key="parallel-request").reason == (
        "proposal_reservation_in_progress"
    )

    first_ref = _ref("b", "c")
    first_head = store.commit_framing_proposal(
        reservation_id=first_lease.reservation_id or "",
        lease_token=first_lease.lease_token,
        proposal_ref=first_ref,
    )
    assert first_head.revision == 1
    assert first_head.proposal_ref == first_ref
    assert store.get_framing_proposal_head(**_scope()) == first_head

    second_lease = _reserve(
        store,
        request_key="request-2",
        request_digest="d" * 64,
        previous_revision_ref=first_ref,
    )
    assert second_lease.status == "lease_acquired"
    second_head = store.commit_framing_proposal(
        reservation_id=second_lease.reservation_id or "",
        lease_token=second_lease.lease_token or "",
        proposal_ref=_ref("e", "f"),
    )
    assert second_head.revision == 2

    replay = _reserve(store, request_key="request-1")
    assert replay.status == "replay"
    assert replay.proposal_ref == first_ref
    changed_digest = _reserve(store, request_key="request-1", request_digest="9" * 64)
    assert changed_digest.status == "conflict"
    assert changed_digest.reason == "request_key_reused_with_changed_binding"


def test_framing_proposal_previous_ref_cas_includes_manifest_and_scope(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path / "control.sqlite3")
    lease = _reserve(store, request_key="initial")
    previous = _ref("b", "c")
    store.commit_framing_proposal(
        reservation_id=lease.reservation_id or "",
        lease_token=lease.lease_token or "",
        proposal_ref=previous,
    )

    same_artifact_wrong_manifest = previous.model_copy(
        update={"manifest_profile_sha256": f"sha256:{'d' * 64}"}
    )
    stale = _reserve(
        store,
        request_key="wrong-manifest",
        request_digest="e" * 64,
        previous_revision_ref=same_artifact_wrong_manifest,
    )
    assert stale.status == "conflict"
    assert stale.reason == "previous_revision_stale"

    unrelated = _reserve(
        store,
        request_key="same-key-other-tenant",
        tenant_id="tenant-b",
    )
    assert unrelated.status == "lease_acquired"


def test_framing_proposal_indeterminate_blocks_only_matching_scope_and_head(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path / "control.sqlite3")
    lease = _reserve(store, request_key="uncertain")
    store.mark_framing_proposal_indeterminate(
        reservation_id=lease.reservation_id or "",
        lease_token=lease.lease_token or "",
    )

    same_key = _reserve(store, request_key="uncertain")
    other_key = _reserve(store, request_key="new-attempt")
    assert same_key.status == "blocked"
    assert same_key.reason == "proposal_outcome_indeterminate"
    assert other_key.status == "blocked"
    assert other_key.reason == "proposal_outcome_indeterminate"

    unrelated = _reserve(store, request_key="unrelated-tenant", tenant_id="tenant-b")
    assert unrelated.status == "lease_acquired"


def test_framing_proposal_expired_lease_cannot_commit_or_be_reacquired(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _store(tmp_path / "control.sqlite3")
    current = [datetime(2026, 12, 23, tzinfo=UTC)]
    monkeypatch.setattr(store_module, "_utc_now", lambda: current[0])
    lease = store.reserve_framing_proposal(
        **_scope(),
        previous_revision_ref=None,
        request_key="expires",
        request_digest=f"sha256:{'a' * 64}",
        lease_ttl_seconds=1,
    )
    assert lease.status == "lease_acquired"
    current[0] += timedelta(seconds=2)

    with pytest.raises(ValueError, match="framing_proposal_lease_expired"):
        store.commit_framing_proposal(
            reservation_id=lease.reservation_id or "",
            lease_token=lease.lease_token or "",
            proposal_ref=_ref("b", "c"),
        )

    assert store.get_framing_proposal_head(**_scope()) is None
    blocked = _reserve(store, request_key="expires")
    assert blocked.status == "blocked"
    assert blocked.reason == "proposal_outcome_indeterminate"
    assert _reserve(store, request_key="other-tenant", tenant_id="tenant-b").status == (
        "lease_acquired"
    )


def test_framing_proposal_sqlite_race_admits_only_one_parallel_writer(tmp_path: Path) -> None:
    database = tmp_path / "control.sqlite3"
    first_store = _store(database)
    second_store = _store(database)
    barrier = Barrier(2)

    def reserve(store: ControlPlaneStore, request_key: str):
        barrier.wait()
        return _reserve(store, request_key=request_key)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(reserve, first_store, "parallel-a")
        second = executor.submit(reserve, second_store, "parallel-b")
        outcomes = (first.result(), second.result())

    assert sorted(outcome.status for outcome in outcomes) == ["blocked", "lease_acquired"]


def test_framing_head_and_replay_commit_rollback_together(tmp_path: Path) -> None:
    database = tmp_path / "control.sqlite3"
    store = _store(database)
    lease = _reserve(store, request_key="atomic")
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_framing_replay_commit
            BEFORE UPDATE OF state ON runtime_framing_proposal_reservations
            WHEN NEW.state = 'committed'
            BEGIN
                SELECT RAISE(ABORT, 'reject replay row');
            END
            """
        )

    with pytest.raises(sqlite3.IntegrityError, match="reject replay row"):
        store.commit_framing_proposal(
            reservation_id=lease.reservation_id or "",
            lease_token=lease.lease_token or "",
            proposal_ref=_ref("b", "c"),
        )

    assert store.get_framing_proposal_head(**_scope()) is None
    assert _reserve(store, request_key="atomic").reason == "proposal_reservation_in_progress"
