"""Reconcile a saved Claim scan prefix against a fresh verified CAS inventory."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from polisyos.core.artifacts import (
    ArtifactID,
    ArtifactIntegrityError,
    FileSystemCAS,
    InventoryCursorPosition,
    InventorySnapshotAnchor,
)
from polisyos.scientist.evidence.claims._pending_checkpoint import (
    ClaimPendingCheckpointStore,
    PendingCheckpointError,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import InventoryResourceProfile


def scan_claim_pending_with_checkpoint(
    *,
    store: FileSystemCAS,
    checkpoint_directory: Path,
    checkpoint_slot: str,
    checkpoint_max_bytes: int,
    disk_reserve_bytes: int,
    checkpoint_every: int,
    context: bytes,
    scratch_directory: Path | None,
    scratch_max_bytes: int | None,
    resource_profile: InventoryResourceProfile | None,
    evaluate: Callable[[ArtifactID, str], bytes | None],
    accept: Callable[[ArtifactID, bytes], None],
) -> None:
    """Scan a complete stock CAS; independently recheck every resumed outcome.

    The checkpoint is a hint, never authority. The verified cursor reconstructs
    its full saved prefix, and ``evaluate`` recomputes each selected outcome.
    Missing, extra or changed saved rows fail the whole scan. The caller must
    only publish after this function returns and its other owner fences pass.
    """
    if type(checkpoint_every) is not int or checkpoint_every < 1:
        raise ValueError("claim_pending_checkpoint_interval_invalid")
    if type(context) is not bytes or not context:
        raise ValueError("claim_pending_checkpoint_context_invalid")
    if checkpoint_directory.resolve(strict=True).is_relative_to(store.root.resolve(strict=True)):
        raise ValueError("claim_pending_checkpoint_inside_cas")
    with ClaimPendingCheckpointStore.open(
        checkpoint_directory,
        slot_id=checkpoint_slot,
        max_bytes=checkpoint_max_bytes,
        disk_reserve_bytes=disk_reserve_bytes,
    ) as checkpoint:
        saved = checkpoint.load()
        if saved is not None and saved.context != context:
            # An owner/head/epoch change invalidates only this owner's saved
            # hint; it cannot authorize skipping any part of the new scan.
            checkpoint.clear()
            saved = None
        snapshot = InventorySnapshotAnchor.model_validate_json(saved.snapshot) if saved else None
        position = InventoryCursorPosition.model_validate_json(saved.position) if saved else None
        saved_count = saved.pending_count if saved else 0
        seen_count = 0
        prefix_checked = saved is None
        staged: list[tuple[str, bytes]] = []
        latest: tuple[InventorySnapshotAnchor, InventoryCursorPosition] | None = None
        committed_count = saved.processed_count if saved else 0

        def check_saved(artifact_id: ArtifactID, kind: str) -> None:
            nonlocal seen_count
            payload = evaluate(artifact_id, kind)
            if payload is None:
                return
            if checkpoint.get_pending(str(artifact_id)) != payload:
                raise PendingCheckpointError("claim_pending_checkpoint_prefix_mismatch")
            seen_count += 1
            accept(artifact_id, payload)

        def commit_position(
            anchor: InventorySnapshotAnchor, next_position: InventoryCursorPosition
        ) -> None:
            nonlocal latest, committed_count
            latest = (anchor, next_position)
            if next_position.processed_count % checkpoint_every:
                return
            checkpoint.commit(
                anchor.model_dump_json().encode(),
                next_position.model_dump_json().encode(),
                staged,
                context=context,
            )
            staged.clear()
            committed_count = next_position.processed_count

        def ensure_prefix() -> None:
            nonlocal prefix_checked
            if not prefix_checked:
                if seen_count != saved_count:
                    raise PendingCheckpointError("claim_pending_checkpoint_prefix_mismatch")
                prefix_checked = True

        cursor = FileSystemCAS._iter_verified_artifact_ids(
            store,
            scratch_directory=scratch_directory,
            scratch_max_bytes=scratch_max_bytes,
            scratch_slot_id=checkpoint_slot,
            resource_profile=resource_profile,
            expected_snapshot=snapshot,
            resume_position=position,
            on_resume_prefix=check_saved if saved else None,
            on_checkpoint=commit_position,
        )
        try:
            for artifact_id in cursor:
                ensure_prefix()
                manifest = store.get_manifest(artifact_id)
                payload = evaluate(artifact_id, manifest.kind)
                if payload is not None:
                    accept(artifact_id, payload)
                    staged.append((str(artifact_id), payload))
            ensure_prefix()
            if latest is not None and latest[1].processed_count != committed_count:
                checkpoint.commit(
                    latest[0].model_dump_json().encode(),
                    latest[1].model_dump_json().encode(),
                    staged,
                    context=context,
                )
        except ArtifactIntegrityError as error:
            if saved is not None and str(error) == "cas_verified_resume_snapshot_changed":
                # The cursor checks this before invoking the consumer callback.
                # A newly changed CAS cut makes only this saved slot obsolete.
                checkpoint.clear()
                return scan_claim_pending_with_checkpoint(
                    store=store,
                    checkpoint_directory=checkpoint_directory,
                    checkpoint_slot=checkpoint_slot,
                    checkpoint_max_bytes=checkpoint_max_bytes,
                    disk_reserve_bytes=disk_reserve_bytes,
                    checkpoint_every=checkpoint_every,
                    context=context,
                    scratch_directory=scratch_directory,
                    scratch_max_bytes=scratch_max_bytes,
                    resource_profile=resource_profile,
                    evaluate=evaluate,
                    accept=accept,
                )
            # In particular, never treat a changed inventory or callback
            # failure as a complete scan, even if a prefix was restored.
            raise
