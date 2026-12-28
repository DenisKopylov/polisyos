"""The filesystem verifier must not materialize the whole selected blob."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts import FileSystemCAS, PutOptions
from polisyos.core.artifacts._integrity_ops import verify_filesystem_artifact


def test_verification_reads_bounded_chunks_and_rejects_late_corruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    payload = b"artifact data\n" * 180_000
    ref = store.put_bytes(payload, PutOptions(kind="test.stream", media_type="text/plain"))
    blob, manifest = store._paths(ref.artifact_id)
    original_open = Path.open
    original_read_bytes = Path.read_bytes
    reads: list[int] = []
    mutate_during_read = False

    class MeasuredReader:
        def __init__(self, wrapped: Any) -> None:
            self.wrapped = wrapped

        def __enter__(self) -> MeasuredReader:
            self.wrapped.__enter__()
            return self

        def __exit__(self, *args: Any) -> Any:
            return self.wrapped.__exit__(*args)

        def fileno(self) -> int:
            return self.wrapped.fileno()

        def read(self, size: int) -> bytes:
            nonlocal mutate_during_read
            assert 0 < size <= 1024 * 1024
            data = self.wrapped.read(size)
            reads.append(len(data))
            if mutate_during_read:
                mutate_during_read = False
                with original_open(blob, "r+b") as writer:
                    writer.seek(-1, 2)
                    writer.write(b"!")
            return data

    def measured_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        opened = original_open(path, *args, **kwargs)
        return MeasuredReader(opened) if path == blob and args == ("rb",) else opened

    def forbid_full_blob_read(path: Path) -> bytes:
        assert path != blob
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "open", measured_open)
    monkeypatch.setattr(Path, "read_bytes", forbid_full_blob_read)

    report = store.verify(ref)
    assert report.ok and report.byte_size == len(payload)
    assert sum(reads) == len(payload) and len(reads) >= 3
    assert max(reads) <= 1024 * 1024

    mutate_during_read = True
    changed = store.verify(ref)
    assert changed.ok is False and changed.error == "blob changed during verification"
    corrupted = verify_filesystem_artifact(ref.artifact_id, blob_path=blob, manifest_path=manifest)
    assert corrupted.ok is False and corrupted.error == "sha256 mismatch"


def test_streaming_integrity_reconciles_manifest_size_and_identity(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    ref = store.put_bytes(b"abc", PutOptions(kind="test.stream", media_type="text/plain"))
    blob, manifest = store._paths(ref.artifact_id)
    original = json.loads(manifest.read_text())

    wrong_size = {**original, "byte_size": 4}
    manifest.write_text(json.dumps(wrong_size))
    result = verify_filesystem_artifact(ref.artifact_id, blob_path=blob, manifest_path=manifest)
    assert result.ok is False and result.error == "byte_size mismatch"

    wrong_identity = {**original, "artifact_id": "sha256:" + "0" * 64}
    manifest.write_text(json.dumps(wrong_identity))
    result = verify_filesystem_artifact(ref.artifact_id, blob_path=blob, manifest_path=manifest)
    assert result.ok is False and result.error == "manifest integrity mismatch"
