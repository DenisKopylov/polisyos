from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from inspect import getfile
from pathlib import Path

from polisyos.core.artifacts import ArtifactWriteOptions, FileSystemCAS, SchemaInfo
from polisyos.fabric.world import (
    SEGMENTS_INDEX_NAME,
    append_world_segment_index,
    emit_doc_meta_facts,
    load_world_facts,
    persist_doc_meta,
    write_world_fact_segment,
)
from polisyos.ir.loading.fact_log import FactProvenance, FactSegmentManifest
from polisyos.ir.world.doc import DocMeta
from polisyos.ir.world.ids import doc_source_id, doc_version_id_from_raw_artifact


def test_normpack_reads_fabric_owner_and_retired_lex_factlog_is_not_importable(
    tmp_path: Path,
) -> None:
    """Read actual selected local fact bytes without taking a product access grant."""
    cas = FileSystemCAS(tmp_path / "cas")
    raw_ref = cas.put_bytes(
        b"local corpus fixture",
        ArtifactWriteOptions(
            kind="test.hyg02.source",
            media_type="text/plain",
            schema=SchemaInfo(name="test.hyg02.source", version="1.0"),
        ),
    )
    raw_id = str(raw_ref.artifact_id)
    url = "https://example.test/hyg02"
    meta = DocMeta(
        doc_source_id=doc_source_id(canonical_url=url, official_id=None),
        doc_version_id=doc_version_id_from_raw_artifact(raw_artifact_id=raw_id),
        canonical_url=url,
        retrieved_at=datetime(2026, 1, 1, tzinfo=UTC),
        mime="text/plain",
        license="public",
        raw_ref=raw_id,
        props={"lex": {"corpus": "lex.corpus"}},
    )
    meta_ref = persist_doc_meta(cas, meta)
    provenance = FactProvenance(source_id="hyg02.fixture", license="public", raw_hash=raw_id)
    facts = emit_doc_meta_facts(
        meta,
        meta_artifact_id=str(meta_ref.artifact_id),
        provenance=provenance,
    )
    root = tmp_path / "selected"
    manifest = write_world_fact_segment(facts, fact_log_root=root, segment_name="lex_fixture")
    append_world_segment_index(manifest, fact_log_root=root)
    missing = FactSegmentManifest(
        segment_id="missing",
        path=str(root / "world" / "missing.parquet"),
        row_count=manifest.row_count,
        sha256=manifest.sha256,
    )
    append_world_segment_index(missing, fact_log_root=root)
    source_paths = (Path(manifest.path), root / "world" / SEGMENTS_INDEX_NAME)
    source_bytes = tuple(member.read_bytes() for member in source_paths)

    malformed = tmp_path / "malformed" / "world" / SEGMENTS_INDEX_NAME
    malformed.parent.mkdir(parents=True)
    malformed.write_text("{}\n", encoding="utf-8")

    script = """
import importlib
import json
import sys
from inspect import getfile
from pathlib import Path

from polisyos.core.artifacts import FileSystemCAS
from polisyos.fabric.world import WorldSegmentError, load_world_fact_manifests, load_world_facts
from polisyos.lex.normpack import select_sources
from polisyos.lex.normpack.types import NormPackBuildRequest

root = Path(sys.argv[1])
cas = FileSystemCAS(root / "cas")
request = NormPackBuildRequest(jurisdiction="UA", as_of="2026-01-01")
columns = ["subject_id", "provenance"]
selected_root = root / "selected"
empty_root = root / "empty"
selected = select_sources.select_doc_sources(cas=cas, fact_log_root=selected_root, request=request)
empty_selection = select_sources.select_doc_sources(cas=cas, fact_log_root=empty_root, request=request)
facts = load_world_facts(selected_root, columns=columns)
empty = load_world_facts(empty_root, columns=columns)

try:
    select_sources.select_doc_sources(cas=cas, fact_log_root=root / "malformed", request=request)
except WorldSegmentError as exc:
    malformed_refused = "invalid world segment index entry" in str(exc)
else:
    malformed_refused = False

try:
    importlib.import_module("polisyos.lex.factlog")
except ModuleNotFoundError as exc:
    legacy_missing = exc.name
else:
    legacy_missing = None

print(json.dumps({
    "legacy_missing": legacy_missing,
    "same_reader": select_sources.load_world_facts is load_world_facts,
    "reader_module": select_sources.load_world_facts.__module__,
    "reader_origin": str(Path(getfile(load_world_facts)).resolve()),
    "legacy_loaded": "polisyos.lex.factlog" in sys.modules,
    "selected": selected,
    "manifest_ids": [item.segment_id for item in load_world_fact_manifests(selected_root)],
    "fact_columns": list(facts.columns),
    "fact_count": len(facts),
    "provenance": [json.loads(item) for item in facts["provenance"]],
    "empty_selection": empty_selection,
    "empty_columns": list(empty.columns),
    "empty": empty.empty,
    "malformed_refused": malformed_refused,
}))
"""
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "legacy_missing": "polisyos.lex.factlog",
        "same_reader": True,
        "reader_module": "polisyos.fabric.world.store.segments",
        "reader_origin": str(Path(getfile(load_world_facts)).resolve()),
        "legacy_loaded": False,
        "selected": [meta.doc_source_id],
        "manifest_ids": [manifest.segment_id, missing.segment_id],
        "fact_columns": ["subject_id", "provenance"],
        "fact_count": len(facts),
        "provenance": [
            {"source_id": "hyg02.fixture", "license": "public", "raw_hash": raw_id, "notes": []}
        ]
        * len(facts),
        "empty_selection": [],
        "empty_columns": ["subject_id", "provenance"],
        "empty": True,
        "malformed_refused": True,
    }
    assert tuple(member.read_bytes() for member in source_paths) == source_bytes
