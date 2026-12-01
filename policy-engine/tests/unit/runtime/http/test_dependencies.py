from __future__ import annotations

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts.ids import ArtifactID
from polisyos.runtime.http.dependencies import parse_artifact_ids


def test_parse_artifact_ids_validates_native_values() -> None:
    values = ["sha256:" + "a" * 64, "sha256:" + "b" * 64]

    assert parse_artifact_ids(values) == [ArtifactID(value) for value in values]


def test_parse_artifact_ids_rejects_invalid_value() -> None:
    with pytest.raises(ValidationError):
        parse_artifact_ids(["sha256:" + "a" * 64, "not-an-artifact-id"])
