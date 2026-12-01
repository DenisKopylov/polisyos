from __future__ import annotations

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.components._cli_crypto import _normalize_artifact_ref


def test_normalize_artifact_ref_accepts_wire_and_bare_hex_forms() -> None:
    digest = "a" * 64
    expected = ArtifactID("sha256:" + digest)

    assert _normalize_artifact_ref("sha256:" + digest) == expected
    assert _normalize_artifact_ref(digest) == expected


def test_normalize_artifact_ref_rejects_invalid_values() -> None:
    with pytest.raises(ValidationError):
        _normalize_artifact_ref("sha256:" + "g" * 64)

    with pytest.raises(ValueError, match="Invalid artifact reference"):
        _normalize_artifact_ref("not-an-artifact-id")
