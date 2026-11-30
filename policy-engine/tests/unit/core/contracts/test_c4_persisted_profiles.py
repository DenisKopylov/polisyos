from __future__ import annotations

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import ArtifactID
from polisyos.core.contracts.c4_persisted_profiles import c4_framed_semantic_projection_digest


def test_c4_projection_validates_the_stored_artifact_id() -> None:
    def digest(selected: object) -> str:
        return c4_framed_semantic_projection_digest("claim_ledger_head", {"artifact_id": selected})

    class DisplayId(ArtifactID):
        def __str__(self) -> str:
            return "display label"

    wire = "sha256:" + "a" * 64
    assert digest(ArtifactID.model_validate(wire)) == digest(wire)
    assert digest(DisplayId.model_construct(wire)) == digest(wire)
    with pytest.raises(ValidationError):
        digest(DisplayId.model_construct("invalid id"))
