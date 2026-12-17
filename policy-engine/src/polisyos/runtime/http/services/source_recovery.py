"""Decommission and restore one dedicated local source profile."""

from __future__ import annotations

import os
import stat
from collections import defaultdict, deque
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import TYPE_CHECKING, Literal, cast

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    artifact_manifest_profile_sha256,
)
from polisyos.core.artifacts.backends.config import ArtifactStoreConfig, build_artifact_store

from .source_retirement import SourceDeliveryRefusedError, SourceRetirementService

if TYPE_CHECKING:
    from polisyos.core.security import AccessScope
    from polisyos.fabric.connectors import ConnectorCacheStore, PrefetchScheduler
    from polisyos.fabric.ingestion import SourceRightsJournal


class SourceRetirementReceipt(BaseModel):
    """Keep source authority identity and observed placement effects separate."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    schema_version: Literal["runtime.source_retirement.v1"] = "runtime.source_retirement.v1"
    actor_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    cell_id: str = Field(min_length=1)
    grant_id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    revocation_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    rights_revision: int = Field(gt=0)
    observed_at: AwareDatetime
    storage_profile: str = Field(min_length=1)
    shared_cas_retain_until: AwareDatetime
    managed_file: Literal["deleted", "already_absent"]
    cache_entries_removed: int = Field(ge=0)
    schedule_stopped: Literal[True] = True
    shared_cas: Literal["retained_for_history_with_current_access_restricted"] = (
        "retained_for_history_with_current_access_restricted"
    )
    backup: Literal["offline_quarantine_only"] = "offline_quarantine_only"


@dataclass(frozen=True, slots=True)
class SourceRestoreResult:
    """Identify the newly isolated store and independently checked selection."""

    cas: FileSystemCAS
    admitted: tuple[ArtifactRef, ...]
    withheld: tuple[ArtifactRef, ...]


def _inventory_refs(store: FileSystemCAS) -> tuple[ArtifactRef, ...]:
    inventory = store.inventory_snapshot()
    if inventory.verdict != "pass":
        raise ValueError("source_restore_copy_inventory_unavailable")
    views: dict[tuple[str, str], ArtifactRef] = {}
    for entry in inventory.entries:
        manifest = entry.manifest
        profile = artifact_manifest_profile_sha256(manifest)
        views[str(manifest.artifact_id), profile] = ArtifactRef(
            artifact_id=manifest.artifact_id,
            kind=manifest.kind,
            media_type=manifest.media_type,
            manifest_profile_sha256=profile,
        )
    return tuple(views.values())


def _transferable_refs(
    store: FileSystemCAS, admitted: list[ArtifactRef]
) -> tuple[list[ArtifactRef], list[ArtifactRef]]:
    """Retain only the exact material closure that native CAS can admit."""
    selected = {(str(ref.artifact_id), ref.manifest_profile_sha256): ref for ref in admitted}
    successors: dict[tuple[str, str | None], list[tuple[str, str | None]]] = defaultdict(list)
    refused: deque[tuple[str, str | None]] = deque()
    for identity, ref in selected.items():
        for edge in store.get_manifest(ref).inputs:
            ancestor = str(edge.artifact_id), edge.manifest_profile_sha256
            if ancestor in selected:
                successors[ancestor].append(identity)
            else:
                refused.append(identity)
    withheld: list[ArtifactRef] = []
    while refused:
        current = refused.popleft()
        ref = selected.pop(current, None)
        if ref is not None:
            withheld.append(ref)
            refused.extend(successors[current])
    return list(selected.values()), withheld


@dataclass(frozen=True, slots=True, kw_only=True)
class LocalSourceRecovery:
    """Operate only the confirmed disposable placements of a local source profile."""

    journal: SourceRightsJournal
    delivery: SourceRetirementService
    operator_subjects: frozenset[str]
    workspace: Path
    connector_id: str
    managed_filename: str
    shared_cas_retain_until: datetime
    scheduler: PrefetchScheduler
    cache: ConnectorCacheStore

    def __post_init__(self) -> None:
        """Require independently configured existing storage and an exact file name."""
        if (
            not self.operator_subjects
            or not self.connector_id
            or self.shared_cas_retain_until.utcoffset() is None
            or self.shared_cas_retain_until <= datetime.now(UTC)
            or self.workspace != self.workspace.resolve(strict=True)
            or not self.workspace.is_dir()
            or self.managed_filename in {"", ".", ".."}
            or Path(self.managed_filename).name != self.managed_filename
        ):
            raise ValueError("source_recovery_profile_invalid")
        if self.journal is not self.delivery.rights:
            raise ValueError("source_recovery_requires_live_delivery_journal")

    def _operator(self, scope: AccessScope) -> None:
        if (
            scope.principal_type != "user"
            or not scope.mfa_verified
            or scope.user_sub not in self.operator_subjects
            or not self.delivery.covers(scope)
        ):
            raise PermissionError("local_source_recovery_operator_not_admitted")

    def _remove_managed_copy(self, expected_sha256: str) -> Literal["deleted", "already_absent"]:
        def identity(file: os.stat_result) -> tuple[int, int, int, int, int]:
            return file.st_dev, file.st_ino, file.st_size, file.st_mtime_ns, file.st_ctime_ns

        parent = os.open(self.workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                descriptor = os.open(
                    self.managed_filename, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent
                )
            except FileNotFoundError:
                return "already_absent"
            with os.fdopen(descriptor, "rb") as handle:
                before = os.fstat(handle.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                    raise ValueError("source_recovery_managed_copy_not_exclusive")
                checksum = sha256()
                while chunk := handle.read(64 * 1024):
                    checksum.update(chunk)
                named = os.stat(self.managed_filename, dir_fd=parent, follow_symlinks=False)
                if (
                    identity(named) != identity(before)
                    or identity(os.fstat(handle.fileno())) != identity(before)
                    or f"sha256:{checksum.hexdigest()}" != expected_sha256
                ):
                    raise ValueError("source_recovery_managed_copy_mismatch")
                os.unlink(self.managed_filename, dir_fd=parent)
                os.fsync(parent)
            return "deleted"
        finally:
            os.close(parent)

    async def decommission(
        self, *, scope: AccessScope, grant_id: str, revocation_sha256: str
    ) -> SourceRetirementReceipt:
        """Drain one dedicated schedule and remove its verified disposable copy."""
        self._operator(scope)
        head = self.journal.current_head(grant_id)
        if (
            head.status != "revoked"
            or head.current_event_sha256 != revocation_sha256
            or scope.cell_id is None
            or (head.grant.recipient.tenant_id, head.grant.recipient.cell_id)
            != (scope.tenant_id, scope.cell_id)
        ):
            raise PermissionError("source_recovery_current_revocation_not_established")

        await self.scheduler.stop()
        cache_entries = self.cache.hard_delete(connector_id=self.connector_id)
        outcome = self._remove_managed_copy(head.grant.source_sha256)
        receipt = SourceRetirementReceipt(
            actor_id=scope.user_sub,
            tenant_id=scope.tenant_id,
            cell_id=scope.cell_id,
            grant_id=grant_id,
            source_id=head.grant.source_id,
            revocation_sha256=revocation_sha256,
            rights_revision=head.rights_revision,
            observed_at=datetime.now(UTC),
            storage_profile=head.grant.storage_profile,
            shared_cas_retain_until=self.shared_cas_retain_until,
            managed_file=outcome,
            cache_entries_removed=cache_entries,
        )
        return self._record_retirement(receipt)

    def _receipt_path(self, grant_id: str, event_sha256: str) -> Path:
        digest = sha256(f"{grant_id}\0{event_sha256}".encode()).hexdigest()
        return self.workspace / ".retired-sources" / f"{digest}.json"

    def _record_retirement(self, receipt: SourceRetirementReceipt) -> SourceRetirementReceipt:
        """Persist first verified placement outcomes outside the backed-up store."""
        target = self._receipt_path(receipt.grant_id, receipt.revocation_sha256)
        target.parent.mkdir(mode=0o700, exist_ok=True)
        if target.parent.is_symlink():
            raise ValueError("source_retirement_receipt_directory_not_admitted")
        with NamedTemporaryFile(dir=target.parent) as temporary:
            temporary.write((receipt.model_dump_json() + "\n").encode())
            temporary.flush()
            os.fsync(temporary.fileno())
            try:
                os.link(temporary.name, target)
            except FileExistsError:
                if target.is_symlink():
                    raise ValueError("source_retirement_receipt_conflicts") from None
                existing = SourceRetirementReceipt.model_validate_json(target.read_bytes())
                if (
                    existing.grant_id != receipt.grant_id
                    or existing.revocation_sha256 != receipt.revocation_sha256
                    or existing.rights_revision != receipt.rights_revision
                ):
                    raise ValueError("source_retirement_receipt_conflicts") from None
                return existing
        directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return receipt

    def _require_retirement(self, receipt: SourceRetirementReceipt, *, scope: AccessScope) -> None:
        head = self.journal.current_head(receipt.grant_id)
        receipt_path = self._receipt_path(receipt.grant_id, receipt.revocation_sha256)
        if (
            head.status != "revoked"
            or head.current_event_sha256 != receipt.revocation_sha256
            or head.rights_revision != receipt.rights_revision
            or head.grant.source_id != receipt.source_id
            or head.grant.storage_profile != receipt.storage_profile
            or datetime.now(UTC) >= receipt.shared_cas_retain_until
            or (receipt.tenant_id, receipt.cell_id) != (scope.tenant_id, scope.cell_id)
            or (head.grant.recipient.tenant_id, head.grant.recipient.cell_id)
            != (receipt.tenant_id, receipt.cell_id)
            or receipt_path.parent.is_symlink()
            or receipt_path.is_symlink()
            or not receipt_path.is_file()
            or SourceRetirementReceipt.model_validate_json(receipt_path.read_bytes()) != receipt
        ):
            raise PermissionError("source_restore_retirement_replay_refused")

    def restore(
        self,
        *,
        operator: AccessScope,
        reader: AccessScope,
        retirement: SourceRetirementReceipt,
        backup: Path,
        target: Path,
    ) -> SourceRestoreResult:
        """Import offline and publish only verified, currently authorized artifact views."""
        self._operator(operator)
        self._require_retirement(retirement, scope=operator)
        if (
            (operator.tenant_id, operator.cell_id) != (reader.tenant_id, reader.cell_id)
            or reader.cell_id is None
            or target.parent != self.workspace
            or target.exists()
            or target.is_symlink()
        ):
            raise ValueError("source_restore_target_not_admitted")

        def scoped(root: Path) -> FileSystemCAS:
            return cast(
                "FileSystemCAS",
                build_artifact_store(
                    ArtifactStoreConfig(backend="filesystem", root=str(root)),
                    tenant_id=reader.tenant_id,
                    cell_id=reader.cell_id,
                ),
            )

        allowed: list[ArtifactRef] = []
        withheld: list[ArtifactRef] = []
        with TemporaryDirectory(prefix=".source-quarantine-", dir=self.workspace) as staging:
            private = Path(staging)
            imported = scoped(private / "backup-cas")
            imported.import_subgraph(backup, verify_integrity=True)
            sandbox = replace(self.delivery, cas=imported)
            for ref in _inventory_refs(imported):
                try:
                    with sandbox.hold_current_delivery(ref, scope=reader):
                        allowed.append(ref)
                except SourceDeliveryRefusedError:
                    withheld.append(ref)

            allowed, incomplete_ownership = _transferable_refs(imported, allowed)
            withheld.extend(incomplete_ownership)
            candidate_path = private / "admitted-cas"
            candidate_path.mkdir(mode=0o700)
            candidate = scoped(candidate_path)
            if allowed:
                transfer = private / "admitted-views"
                imported.export_subgraph(allowed, transfer, compress=False)
                candidate.import_subgraph(transfer, verify_integrity=True)
            expected = {ref.model_dump_json() for ref in allowed}
            if {ref.model_dump_json() for ref in _inventory_refs(candidate)} != expected:
                raise ValueError("source_restore_admitted_inventory_mismatch")
            with sandbox.hold_current_deliveries(tuple(allowed), scope=reader) as fence:
                self._require_retirement(retirement, scope=operator)
                fence.require_current_time()
                target.mkdir(mode=0o700)
                try:
                    candidate_path.rename(target / "cas")
                except OSError:
                    target.rmdir()
                    raise
                directory = os.open(self.workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)

        return SourceRestoreResult(scoped(target / "cas"), tuple(allowed), tuple(withheld))
