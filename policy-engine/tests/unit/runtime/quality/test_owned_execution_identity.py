"""The selected SQL model and materialization jointly determine the replay rule."""

import pytest

from polisyos.core.artifacts import ArtifactRef
from polisyos.runtime.quality.authority import AuthorityEnvelopeError
from polisyos.runtime.quality.owned_execution_identity import _sql_input_rule


def _selected(kind: str, digit: str) -> ArtifactRef:
    return ArtifactRef(
        artifact_id="sha256:" + digit * 64,
        kind=kind,
        media_type="application/json",
        manifest_profile_sha256="sha256:" + "e" * 64,
    )


def test_same_model_and_resolution_cannot_cross_legacy_and_keyed_profiles() -> None:
    """A partial, reordered or unselected pair cannot inherit either replay law."""
    declaration = _selected("ir.model_input_port_declaration", "a")
    resolved = _selected("foundry.resolved_input_binding_manifest", "b")
    assert _sql_input_rule("1.1", None, None) == "restricted-exante-sql-source@1.0"
    assert _sql_input_rule("1.3", declaration, resolved) == (
        "restricted-exante-sql-state-vectors@1.0"
    )
    for version, left, right in (
        ("1.1", declaration, None),
        ("1.1", None, resolved),
        ("1.1", declaration, resolved),
        ("1.3", None, resolved),
        ("1.3", declaration, None),
        ("1.3", None, None),
        ("1.3", resolved, declaration),
        ("1.3", declaration.model_copy(update={"manifest_profile_sha256": None}), resolved),
        ("1.3", declaration, resolved.model_copy(update={"manifest_profile_sha256": None})),
        ("1.3", declaration, resolved.model_copy(update={"media_type": "text/plain"})),
        ("1.2", declaration, resolved),
    ):
        with pytest.raises(AuthorityEnvelopeError, match="debug_source_input_profile_mismatch"):
            _sql_input_rule(version, left, right)
