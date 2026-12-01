from __future__ import annotations

from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.audit._assembler_provenance import _extract_provenance_artifact_id


def test_extract_provenance_artifact_id_validates_native_and_nested_values() -> None:
    wire = "sha256:" + "a" * 64
    expected = ArtifactID(wire)

    assert _extract_provenance_artifact_id(wire) == expected
    assert _extract_provenance_artifact_id({"artifact_id": wire}) == expected
    assert _extract_provenance_artifact_id("not-an-artifact-id") is None
    assert _extract_provenance_artifact_id({"artifact_id": "not-an-artifact-id"}) is None
    assert _extract_provenance_artifact_id({"artifact_id": 1}) is None
