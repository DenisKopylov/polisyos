from __future__ import annotations

from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactOwnershipError,
    ArtifactReadOnlyUnavailableError,
    ExactManifestViewAccessReader,
    FileSystemCAS,
    PutOptions,
    SchemaInfo,
)


@pytest.mark.unit
def test_read_only_tenant_opener_enforces_scope_without_writes(tmp_path: Path) -> None:
    """A stock read-only handle reads only the selected tenant's CAS views."""
    root = tmp_path / "cas"
    writer = FileSystemCAS(root).for_tenant("tenant-a", cell_id="cell-a")
    ref = writer.put_bytes(
        b"tenant-scoped-payload",
        PutOptions(
            kind="test.scoped-read",
            media_type="application/octet-stream",
            schema=SchemaInfo(name="test.scoped-read", version="1.0"),
        ),
        return_selected_profile=True,
    )
    before = {
        path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()
    }

    reader = FileSystemCAS.open_existing_read_only_for_tenant(
        root,
        tenant_id="tenant-a",
        cell_id="cell-a",
    )
    assert reader.has_scoped_read_owner(tenant_id="tenant-a", cell_id="cell-a")
    assert not reader.has_scoped_read_owner(tenant_id="tenant-b", cell_id="cell-a")
    assert isinstance(reader, ExactManifestViewAccessReader)
    assert reader.can_read_manifest_view(
        ref.artifact_id,
        ref.manifest_profile_sha256,
        tenant_id="tenant-a",
        cell_id="cell-a",
    )
    assert not reader.can_read_manifest_view(
        ref.artifact_id,
        ref.manifest_profile_sha256,
        tenant_id="tenant-b",
        cell_id="cell-a",
    )
    assert reader.get_bytes(ref) == b"tenant-scoped-payload"
    assert reader.verify(ref).ok
    assert not hasattr(reader, "put_bytes")
    assert not hasattr(reader, "put_json")

    foreign = FileSystemCAS.open_existing_read_only_for_tenant(
        root,
        tenant_id="tenant-b",
        cell_id="cell-a",
    )
    with pytest.raises(ArtifactOwnershipError):
        foreign.get_bytes(ref)

    unscoped = FileSystemCAS.open_existing_read_only(root)
    assert not unscoped.has_scoped_read_owner(tenant_id="tenant-a", cell_id=None)
    after = {
        path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()
    }
    assert after == before


@pytest.mark.unit
def test_read_only_tenant_opener_rejects_noncanonical_scope_before_open(tmp_path: Path) -> None:
    """Malformed tenant scope cannot be normalized into a different owner."""
    root = tmp_path / "missing-cas"
    with pytest.raises(ValueError, match="tenant_scope_invalid"):
        FileSystemCAS.open_existing_read_only_for_tenant(root, tenant_id=" tenant-a ")
    with pytest.raises(ValueError, match="tenant_scope_invalid"):
        FileSystemCAS.open_existing_read_only_for_tenant(root, tenant_id="  ")
    with pytest.raises(ArtifactReadOnlyUnavailableError):
        FileSystemCAS.open_existing_read_only_for_tenant(root, tenant_id="tenant-a")
    assert not root.exists()
