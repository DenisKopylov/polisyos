from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from polisyos.core.artifacts import (
    ArtifactOwnershipError,
    ArtifactRef,
    ArtifactWriteOptions,
    FileSystemCAS,
    InputRef,
    ProducerInfo,
    SchemaInfo,
    WarningRecord,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.migration import MigrationMaterial
from tools.ops_runners.migrations.selected_session import read_selected_session

pytestmark = pytest.mark.unit
PRODUCT_ROOT = Path(__file__).resolve().parents[3]
SOURCE = PRODUCT_ROOT / "tests/_data/fabric/migrations/record_session_v1.json"
GOLDEN = PRODUCT_ROOT / "tests/_golden/contract/migrations/record_session_v2.json"
TENANT = "selected-session-fixture"


def _source() -> dict[str, Any]:
    """Read the small repository-owned synthetic v1 session."""
    return json.loads(SOURCE.read_bytes())


def _snapshot(root: Path) -> dict[Path, bytes]:
    """Capture all files in the small fixture CAS to prove reads are inert."""
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def _put_session(
    root: Path,
    data: dict[str, Any],
    *,
    version: str = "1.0",
    inputs: list[InputRef] | None = None,
    warnings: list[WarningRecord] | None = None,
) -> ArtifactRef:
    """Persist one synthetic, tenant-owned source with a chosen schema profile."""
    store = FileSystemCAS(root).for_tenant(TENANT)
    return store.put_json(
        data,
        ArtifactWriteOptions(
            kind="fabric.record_session",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.fabric.RecordSession", version=version),
            producer=ProducerInfo(component="tests.migration.selected_session", version="1.0"),
            inputs=inputs,
            warnings=warnings,
        ),
        CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )


def test_read_selected_session_pins_exact_profile_and_is_read_only(tmp_path: Path) -> None:
    """The selected profile, v1 schema and raw payload digest stay bound."""
    root = tmp_path / "cas"
    source = _source()
    ref = _put_session(root, source)
    before = _snapshot(root)

    selected = read_selected_session(root, ref, tenant_id=TENANT)
    actual_source, material = selected.value, selected.material

    assert actual_source == source
    typed = MigrationMaterial.model_validate(material)
    assert typed.ref.manifest_profile_sha256 == ref.manifest_profile_sha256
    assert typed.schema_name == "polisyos.fabric.RecordSession"
    assert typed.schema_version == "1.0"
    assert typed.payload_sha256 == ref.artifact_id.root
    assert _snapshot(root) == before


def test_read_selected_session_rejects_wrong_tenant(tmp_path: Path) -> None:
    """A valid profile does not bypass the CAS ownership index."""
    root = tmp_path / "cas"
    ref = _put_session(root, _source())
    before = _snapshot(root)

    with pytest.raises(ArtifactOwnershipError):
        read_selected_session(root, ref, tenant_id="another-tenant")

    assert _snapshot(root) == before


def test_read_selected_session_requires_profile_and_v1_schema(tmp_path: Path) -> None:
    """Default-view aliases and v2 artifacts cannot masquerade as selected v1."""
    root = tmp_path / "cas"
    ref = _put_session(root, _source())
    unselected = ArtifactRef(
        artifact_id=ref.artifact_id,
        kind=ref.kind,
        media_type=ref.media_type,
    )
    with pytest.raises(ValueError, match="manifest_profile_required"):
        read_selected_session(root, unselected, tenant_id=TENANT)

    v2 = json.loads(GOLDEN.read_bytes())
    v2_root = tmp_path / "v2-cas"
    v2_ref = _put_session(v2_root, v2, version="2.0")
    with pytest.raises(ValueError, match="schema_unsupported"):
        read_selected_session(v2_root, v2_ref, tenant_id=TENANT)


def test_read_selected_session_refuses_restricted_or_lineaged_sources(tmp_path: Path) -> None:
    """A plain JSON generation cannot discard restrictions or source lineage."""
    restricted_root = tmp_path / "restricted-cas"
    restricted_ref = _put_session(
        restricted_root,
        _source(),
        warnings=[WarningRecord(code="review", msg="owner review required")],
    )
    with pytest.raises(ValueError, match="source_requires_owner_reissue"):
        read_selected_session(restricted_root, restricted_ref, tenant_id=TENANT)

    lineage_root = tmp_path / "lineaged-cas"
    evidence = (
        FileSystemCAS(lineage_root)
        .for_tenant(TENANT)
        .put_json(
            {"session_id": _source()["session_id"]},
            ArtifactWriteOptions(
                kind="fabric.evidence_bundle",
                media_type="application/json",
                schema=SchemaInfo(name="polisyos.fabric.EvidenceBundle", version="1.0"),
            ),
            return_selected_profile=True,
        )
    )
    edge = InputRef(
        artifact_id=evidence.artifact_id,
        role="fabric.ingestion.evidence",
        manifest_profile_sha256=evidence.manifest_profile_sha256,
    )
    lineaged_ref = _put_session(lineage_root, _source(), inputs=[edge])
    with pytest.raises(ValueError, match="source_lineage_requires_owner_reissue"):
        read_selected_session(lineage_root, lineaged_ref, tenant_id=TENANT)
