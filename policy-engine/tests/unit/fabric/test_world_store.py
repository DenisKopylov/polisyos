from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from pydantic import ValidationError

from polisyos.core.observability import get_metrics, get_tracer
from polisyos.fabric.world.providers import resolve_world_observability
from polisyos.fabric.world.store import (
    WorldFactError,
    WorldSegmentError,
    WorldSegmentGCReport,
    append_world_segment_index,
    emit_doc_meta_facts,
    emit_edge_fact,
    emit_world_node_facts,
    gc_world_segments,
    load_world_fact_manifests,
    load_world_facts,
    stable_world_provenance_v1,
    vacuum_world_segment_index,
    write_world_fact_segment,
)
from polisyos.ir.world.abi import EdgeKind, NodeKind
from polisyos.ir.world.claim import Claim, ClaimSourceKind
from polisyos.ir.world.doc import DocMeta
from polisyos.ir.world.ids import doc_source_id, doc_version_id_from_raw_artifact

REPO_ROOT = Path(__file__).resolve().parents[3]
WORLD_FACADE = REPO_ROOT / "src" / "polisyos" / "fabric" / "world" / "__init__.py"
UNCONDITIONAL_WRITE_DELTA = frozenset(
    {
        "WorldSnapshotBackendUnavailable",
        "WorldSnapshotFactWrite",
        "WorldSnapshotNodeWrite",
        "WorldSnapshotWriteRequest",
        "write_world_snapshot",
    }
)

ENTITY_RESOLUTION_EXPORT_DELTA = frozenset({"resolve_simulation_cohorts"})
_EXPECTED_LEGACY_WORLD_EXPORTS = frozenset(
    {
        "SEGMENTS_INDEX_NAME",
        "WorldFactError",
        "WorldIDError",
        "WorldSegmentError",
        "WorldStoreError",
        "WorldValidationError",
        "append_world_segment_index",
        "emit_attr_fact",
        "emit_claim_facts",
        "emit_doc_fragment_facts",
        "emit_doc_meta_facts",
        "emit_edge_fact",
        "emit_world_event_facts",
        "emit_world_node_facts",
        "event_world_provenance_v1",
        "load_world_fact_manifests",
        "load_world_facts",
        "persist_claim",
        "persist_conflict_set",
        "persist_doc_fragment",
        "persist_doc_meta",
        "persist_fact_segment_manifest",
        "persist_quality_report",
        "persist_trust_assessment",
        "persist_world_event",
        "stable_world_provenance_v1",
        "validate_claim_id",
        "validate_conflict_set_id",
        "validate_doc_fragment_ids",
        "validate_doc_meta_ids",
        "validate_fact_is_world_abi",
        "validate_quality_report_id",
        "validate_trust_assessment_id",
        "validate_world_event_id",
        "validate_world_facts",
        "write_world_fact_segment",
    }
)
_EXPECTED_MATERIALIZATION_WORLD_EXPORTS = frozenset(
    {
        "MergeStrategy",
        "WorldArtifactReadError",
        "WorldKuzuCopyError",
        "WorldKuzuImportError",
        "WorldKuzuNotAvailable",
        "WorldMaterializationError",
        "WorldMaterializationPolicy",
        "WorldMaterializeSegmentStats",
        "WorldMaterializeStats",
        "WorldMergeConflict",
        "WorldSchemaError",
        "WorldSegmentHashMismatch",
        "apply_world_segment",
        "ensure_world_kuzu_schema",
        "ensure_world_materialized",
        "ensure_world_schema",
        "materialize_world_duckdb_from_fact_log",
        "materialize_world_kuzu_from_duckdb",
    }
)


def _artifact_id(value: str) -> str:
    return f"sha256:{value * 64}"


def test_emit_doc_meta_facts_idempotent_fact_ids() -> None:
    raw_ref = _artifact_id("0")
    meta_artifact_id = _artifact_id("1")
    canonical_url = "https://example.com/doc"

    meta = DocMeta(
        doc_source_id=doc_source_id(canonical_url=canonical_url, official_id=None),
        doc_version_id=doc_version_id_from_raw_artifact(raw_artifact_id=raw_ref),
        canonical_url=canonical_url,
        official_id=None,
        retrieved_at=datetime(2026, 1, 1, tzinfo=UTC),
        mime="text/html",
        license="public",
        raw_ref=raw_ref,
    )

    provenance = stable_world_provenance_v1()
    facts1 = emit_doc_meta_facts(
        meta,
        meta_artifact_id=meta_artifact_id,
        provenance=provenance,
    )
    facts2 = emit_doc_meta_facts(
        meta,
        meta_artifact_id=meta_artifact_id,
        provenance=provenance,
    )

    ids1 = Counter(f.fact_id for f in facts1)
    ids2 = Counter(f.fact_id for f in facts2)
    assert ids1 == ids2

    def _payload_key(fact) -> tuple:
        return (
            fact.subject_id,
            fact.predicate_id,
            fact.object_value,
            fact.target_id,
            fact.valid_time,
        )

    payload1 = Counter(_payload_key(fact) for fact in facts1)
    payload2 = Counter(_payload_key(fact) for fact in facts2)
    assert payload1 == payload2


def test_emit_edge_fact_requires_target() -> None:
    provenance = stable_world_provenance_v1()
    with pytest.raises(WorldFactError):
        emit_edge_fact(
            src_id="doc.source",
            edge_kind=EdgeKind.DOC_HAS_VERSION,
            dst_id="",
            provenance=provenance,
        )


def test_claim_doc_requires_citations_contract_guardrail() -> None:
    with pytest.raises(ValidationError):
        Claim(
            claim_id="claim.test",
            predicate_id="predicate.test",
            subject_text="subject",
            value_text="value",
            confidence="0.5",
            source_kind=ClaimSourceKind.DOC,
            citations=[],
        )


def test_write_world_fact_segment_roundtrip(tmp_path: Path) -> None:
    provenance = stable_world_provenance_v1()
    facts = []
    facts.extend(
        emit_world_node_facts(
            node_id="doc.source",
            kind=NodeKind.DOC_SOURCE,
            label="Doc",
            artifact_id=None,
            props_ref=None,
            provenance=provenance,
        )
    )
    facts.extend(
        emit_world_node_facts(
            node_id="doc.version",
            kind=NodeKind.DOC_VERSION,
            label=None,
            artifact_id=_artifact_id("2"),
            props_ref=None,
            provenance=provenance,
        )
    )
    facts.append(
        emit_edge_fact(
            src_id="doc.source",
            edge_kind=EdgeKind.DOC_HAS_VERSION,
            dst_id="doc.version",
            provenance=provenance,
        )
    )

    manifest = write_world_fact_segment(
        facts,
        fact_log_root=tmp_path,
        segment_name="World Segment 1",
    )
    append_world_segment_index(manifest, fact_log_root=tmp_path)

    manifests = load_world_fact_manifests(tmp_path)
    assert len(manifests) == 1

    manifest_path = Path(manifest.path)
    df = pd.read_parquet(manifest_path)
    required_columns = {
        "fact_id",
        "schema_version",
        "subject_id",
        "predicate_id",
        "object_value",
        "target_id",
        "valid_time",
        "tx_time",
        "provenance",
        "trust",
        "legal",
    }
    assert required_columns.issubset(df.columns)
    assert manifest.row_count == len(df)

    digest = sha256(manifest_path.read_bytes()).hexdigest()
    assert manifest.sha256 == digest


def test_concurrent_world_segment_index_appends_are_not_corrupt(tmp_path: Path) -> None:
    provenance = stable_world_provenance_v1()
    facts = emit_world_node_facts(
        node_id="doc.source",
        kind=NodeKind.DOC_SOURCE,
        label="Doc",
        artifact_id=None,
        props_ref=None,
        provenance=provenance,
    )
    base_manifest = write_world_fact_segment(
        facts,
        fact_log_root=tmp_path,
        segment_name="concurrent",
    )

    def _append(index: int) -> None:
        append_world_segment_index(
            base_manifest.model_copy(update={"segment_id": f"segment.{index}"}),
            fact_log_root=tmp_path,
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(_append, range(30)))

    manifests = load_world_fact_manifests(tmp_path)
    assert {manifest.segment_id for manifest in manifests} == {
        f"segment.{index}" for index in range(30)
    }


def test_write_world_segment_wraps_filesystem_errors(tmp_path: Path) -> None:
    (tmp_path / "world").write_text("not a directory", encoding="utf-8")
    with pytest.raises(WorldSegmentError, match="failed to write world fact segment") as error:
        write_world_fact_segment([], fact_log_root=tmp_path, segment_name="blocked")
    assert isinstance(error.value.__cause__, OSError)


@pytest.mark.parametrize("wrap_read_error", [False, True])
def test_load_world_facts_preserves_corrupt_parquet_error_policy(
    tmp_path: Path, wrap_read_error: bool
) -> None:
    from pyarrow import ArrowInvalid

    facts = emit_world_node_facts(
        node_id="doc.corrupt",
        kind=NodeKind.DOC_SOURCE,
        label="Corrupt segment",
        artifact_id=None,
        props_ref=None,
        provenance=stable_world_provenance_v1(),
    )
    manifest = write_world_fact_segment(facts, fact_log_root=tmp_path, segment_name="corrupt")
    append_world_segment_index(manifest, fact_log_root=tmp_path)
    Path(manifest.path).write_bytes(b"not a parquet file")
    expected = WorldSegmentError if wrap_read_error else ArrowInvalid
    with pytest.raises(expected) as error:
        load_world_facts(
            tmp_path,
            columns=["fact_id"],
            read_error_cls=WorldSegmentError if wrap_read_error else None,
        )
    if wrap_read_error:
        assert isinstance(error.value.__cause__, ArrowInvalid)
        assert manifest.path in str(error.value)


@pytest.mark.parametrize("operation", ["write", "read"])
def test_world_segment_io_does_not_reclassify_unexpected_defects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    def unexpected(*args, **kwargs):
        del args, kwargs
        raise RuntimeError("unexpected producer defect")

    if operation == "write":
        monkeypatch.setattr("polisyos.fabric.world.store.segments.write_fact_segment", unexpected)
        with pytest.raises(RuntimeError, match="unexpected producer defect"):
            write_world_fact_segment([], fact_log_root=tmp_path, segment_name="unexpected")
    else:
        from polisyos.ir.loading.fact_log import FactSegmentManifest

        path = tmp_path / "exists.parquet"
        path.touch()
        append_world_segment_index(
            FactSegmentManifest(
                segment_id="unexpected.read", path=str(path), row_count=0, sha256="0" * 64
            ),
            fact_log_root=tmp_path,
        )
        monkeypatch.setattr(pd, "read_parquet", unexpected)
        with pytest.raises(RuntimeError, match="unexpected producer defect"):
            load_world_facts(tmp_path, columns=["fact_id"], read_error_cls=WorldSegmentError)


def test_append_world_segment_index_uses_injected_observability_providers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provenance = stable_world_provenance_v1()
    facts = emit_world_node_facts(
        node_id="doc.source",
        kind=NodeKind.DOC_SOURCE,
        label="Doc",
        artifact_id=None,
        props_ref=None,
        provenance=provenance,
    )
    manifest = write_world_fact_segment(
        facts,
        fact_log_root=tmp_path,
        segment_name="tenant-observable",
    ).model_copy(update={"stats": {"tenant_id": "tenant-explicit"}})

    tracer = get_tracer()
    metrics = get_metrics()
    resolved_calls: list[tuple[object | None, object | None]] = []
    monkeypatch.setattr(
        "polisyos.fabric.world.store.segments.resolve_world_observability",
        lambda **kwargs: (
            resolved_calls.append((kwargs.get("tracer"), kwargs.get("metrics")))
            or SimpleNamespace(tracer=tracer, metrics=metrics)
        ),
    )

    append_world_segment_index(
        manifest,
        fact_log_root=tmp_path,
        tracer=tracer,
        metrics=metrics,
    )

    manifests = load_world_fact_manifests(tmp_path)
    assert [item.segment_id for item in manifests] == [manifest.segment_id]
    assert resolved_calls == [(tracer, metrics)]


def test_resolve_world_observability_uses_factory_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracer = object()
    metrics = object()

    monkeypatch.setattr(
        "polisyos.fabric.world.providers._default_tracer",
        lambda: (_ for _ in ()).throw(AssertionError("global tracer should not be used")),
    )
    monkeypatch.setattr(
        "polisyos.fabric.world.providers._default_metrics",
        lambda: (_ for _ in ()).throw(AssertionError("global metrics should not be used")),
    )

    resolved = resolve_world_observability(
        tracer_factory=lambda: tracer,  # type: ignore[arg-type]
        metrics_factory=lambda: metrics,  # type: ignore[arg-type]
    )

    assert resolved.tracer is tracer
    assert resolved.metrics is metrics


def test_invalid_world_segment_index_fails_closed(tmp_path: Path) -> None:
    index_path = tmp_path / "world" / "_segments.jsonl"
    index_path.parent.mkdir(parents=True)
    index_path.write_text("{not-json}\n", encoding="utf-8")

    with pytest.raises(WorldSegmentError):
        load_world_fact_manifests(tmp_path)


def test_vacuum_world_segment_index_drops_missing_entries(tmp_path: Path) -> None:
    provenance = stable_world_provenance_v1()
    facts = emit_world_node_facts(
        node_id="doc.source",
        kind=NodeKind.DOC_SOURCE,
        label="Doc",
        artifact_id=None,
        props_ref=None,
        provenance=provenance,
    )
    manifest = write_world_fact_segment(
        facts,
        fact_log_root=tmp_path,
        segment_name="vacuum",
    )
    append_world_segment_index(manifest, fact_log_root=tmp_path)
    Path(manifest.path).unlink()

    vacuumed = vacuum_world_segment_index(tmp_path)

    assert vacuumed == []
    assert load_world_fact_manifests(tmp_path) == []


def test_gc_world_segments_keeps_latest_and_unapplied(tmp_path: Path) -> None:
    provenance = stable_world_provenance_v1()
    segment_ids: list[str] = []
    manifests = []
    for index in range(3):
        facts = emit_world_node_facts(
            node_id=f"doc.source.{index}",
            kind=NodeKind.DOC_SOURCE,
            label=f"Doc {index}",
            artifact_id=None,
            props_ref=None,
            provenance=provenance,
        )
        manifest = write_world_fact_segment(
            facts,
            fact_log_root=tmp_path,
            segment_name=f"gc_{index}",
        )
        append_world_segment_index(manifest, fact_log_root=tmp_path)
        manifests.append(manifest)
        segment_ids.append(manifest.segment_id)

    report = gc_world_segments(
        tmp_path,
        applied_segment_ids=segment_ids[:2],
        retain_latest=2,
    )

    assert isinstance(report, WorldSegmentGCReport)
    assert segment_ids[0] in report.deleted_segment_ids
    assert segment_ids[1] in report.retained_segment_ids
    assert segment_ids[2] in report.retained_segment_ids
    assert not Path(manifests[0].path).exists()
    remaining = {manifest.segment_id for manifest in load_world_fact_manifests(tmp_path)}
    assert remaining == set(report.retained_segment_ids)


def _world_facade_export_sets() -> tuple[frozenset[str], frozenset[str]]:
    tree = ast.parse(WORLD_FACADE.read_text(encoding="utf-8"), filename=str(WORLD_FACADE))
    base: set[str] = set()
    materialization: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets
        ):
            assert isinstance(node.value, (ast.List, ast.Tuple))
            base.update(
                element.value
                for element in node.value.elts
                if isinstance(element, ast.Constant) and isinstance(element.value, str)
            )
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "_DUCKDB_AVAILABLE"
        ):
            for descendant in ast.walk(node):
                if (
                    isinstance(descendant, ast.ImportFrom)
                    and descendant.module == "polisyos.fabric.world.materialize"
                ):
                    materialization.update(alias.asname or alias.name for alias in descendant.names)
    return frozenset(base), frozenset(materialization)


_SNAPSHOT_NAMES = frozenset(
    {
        "WorldBranchGovernanceEvidence",
        "WorldBranchRecord",
        "WorldSnapshotRecord",
        "create_world_branch",
        "create_world_snapshot",
        "update_world_branch_head",
    }
)


def _world_facade_subprocess(*, block_duckdb: bool, expected: frozenset[str]) -> dict[str, object]:
    blocker = ""
    if block_duckdb:
        blocker = """
import importlib.machinery
import sys

_path_finder = importlib.machinery.PathFinder

class _DuckDBBlockingPathFinder:
    @classmethod
    def find_spec(cls, fullname, path=None, target=None):
        if fullname == "duckdb" or fullname.startswith("duckdb."):
            return None
        return _path_finder.find_spec(fullname, path, target)

sys.meta_path = [
    _DuckDBBlockingPathFinder if finder is _path_finder else finder
    for finder in sys.meta_path
]
"""
    script = (
        blocker
        + """
import json
import os
import polisyos.fabric.world as world

expected = set(json.loads(os.environ["POLISYOS_EXPECTED_WORLD_EXPORTS"]))
snapshots = set(json.loads(os.environ["POLISYOS_WORLD_SNAPSHOT_NAMES"]))
from polisyos.fabric.world import store
for name in snapshots:
    if name in expected:
        assert getattr(world, name) is getattr(store, name)
    else:
        assert not hasattr(world, name), name
payload = {
    "all": sorted(world.__all__),
    "available": sorted(name for name in expected if hasattr(world, name)),
}
print(json.dumps(payload, sort_keys=True))
"""
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(REPO_ROOT / "src"), env.get("PYTHONPATH", "")])
    env["POLISYOS_WORLD_SNAPSHOT_NAMES"] = json.dumps(sorted(_SNAPSHOT_NAMES))
    env["POLISYOS_EXPECTED_WORLD_EXPORTS"] = json.dumps(sorted(expected))
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_world_facade_executes_source_derived_normal_and_blocked_branches() -> None:
    base, materialization = _world_facade_export_sets()
    legacy_base = base - UNCONDITIONAL_WRITE_DELTA - ENTITY_RESOLUTION_EXPORT_DELTA
    expected_base = (
        _EXPECTED_LEGACY_WORLD_EXPORTS | UNCONDITIONAL_WRITE_DELTA | ENTITY_RESOLUTION_EXPORT_DELTA
    )

    assert len(legacy_base) == 36
    assert legacy_base == _EXPECTED_LEGACY_WORLD_EXPORTS
    assert base == expected_base
    assert materialization == _EXPECTED_MATERIALIZATION_WORLD_EXPORTS
    assert "WorldMaterializationPolicy" in materialization
    assert base.isdisjoint(materialization)

    import polisyos.fabric.world as world
    from polisyos.fabric.entity_resolution.cohorts import resolve_simulation_cohorts

    assert world.resolve_simulation_cohorts is resolve_simulation_cohorts
    assert _SNAPSHOT_NAMES.isdisjoint(base | materialization)
    normal_expected = expected_base | _EXPECTED_MATERIALIZATION_WORLD_EXPORTS | _SNAPSHOT_NAMES
    blocked_expected = expected_base
    normal = _world_facade_subprocess(block_duckdb=False, expected=normal_expected)
    blocked = _world_facade_subprocess(block_duckdb=True, expected=blocked_expected)

    assert normal == {"all": sorted(normal_expected), "available": sorted(normal_expected)}
    assert blocked == {"all": sorted(blocked_expected), "available": sorted(blocked_expected)}


def test_world_store_preserves_lazy_snapshot_surface_when_backend_exists() -> None:
    from polisyos.fabric.world import store
    from polisyos.fabric.world.store import snapshots

    for name in snapshots.__all__:
        assert name in store.__all__
        assert getattr(store, name) is getattr(snapshots, name)


def test_world_manifest_validator_assertion_is_not_translated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.fabric.world.store import segments

    index_path = tmp_path / "world" / "_segments.jsonl"
    index_path.parent.mkdir(parents=True)
    index_path.write_text("{}\n")

    def fail_validation(*args, **kwargs):
        raise AssertionError("validator implementation failed")

    monkeypatch.setattr(segments.FactSegmentManifest, "model_validate_json", fail_validation)
    with pytest.raises(AssertionError, match="validator implementation failed"):
        load_world_fact_manifests(tmp_path)


def test_world_segment_metrics_never_publish_zero_for_unreadable_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import nullcontext

    from polisyos.fabric.world.store import segments
    from polisyos.ir.loading.fact_log import FactSegmentManifest

    counts = []
    manifest = FactSegmentManifest(
        segment_id="segment.test",
        path="test.parquet",
        row_count=1,
        sha256="0" * 64,
    )
    metrics = SimpleNamespace(set_fabric_segment_count=lambda *args, **kwargs: counts.append(args))
    tracer = SimpleNamespace(start_as_current_span=lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(
        segments,
        "resolve_world_observability",
        lambda **kwargs: SimpleNamespace(
            tracer=tracer,
            metrics=metrics,
        ),
    )
    index_path = tmp_path / "world" / "_segments.jsonl"
    index_path.parent.mkdir(parents=True)
    index_path.write_text("{invalid}\n")
    with pytest.raises(WorldSegmentError, match="invalid world segment index"):
        append_world_segment_index(manifest, fact_log_root=tmp_path)
    assert counts == []
    assert manifest.model_dump_json() in index_path.read_text()

    def programmer_failure(*args, **kwargs):
        raise AssertionError("index loader implementation failed")

    monkeypatch.setattr(segments, "load_world_fact_manifests", programmer_failure)
    with pytest.raises(AssertionError, match="index loader implementation failed"):
        append_world_segment_index(manifest, fact_log_root=tmp_path)
    assert counts == []


def test_world_segment_gc_retains_invalid_time_but_propagates_assertions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.fabric.world.store import segments
    from polisyos.ir.loading.fact_log import FactSegmentManifest

    manifests = [
        FactSegmentManifest(
            segment_id="segment.invalid",
            path="bad.parquet",
            row_count=1,
            sha256="0" * 64,
            time_end="not-a-time",
        ),
        FactSegmentManifest(
            segment_id="segment.numeric",
            path="numeric.parquet",
            row_count=1,
            sha256="0" * 64,
            time_end=1_700_000_000,
        ),
        FactSegmentManifest(
            segment_id="segment.zero-end-old-start",
            path="zero-end.parquet",
            row_count=1,
            sha256="0" * 64,
            time_start="2020-01-01T00:00:00Z",
            time_end=0,
        ),
        FactSegmentManifest(
            segment_id="segment.old-end-zero-start",
            path="old-end.parquet",
            row_count=1,
            sha256="0" * 64,
            time_start=0,
            time_end="2020-01-01T00:00:00Z",
        ),
        FactSegmentManifest(
            segment_id="segment.latest",
            path="latest.parquet",
            row_count=1,
            sha256="0" * 64,
            time_end="2026-01-01T00:00:00Z",
        ),
    ]
    monkeypatch.setattr(segments, "load_world_fact_manifests", lambda root: manifests)
    options = {
        "applied_segment_ids": [item.segment_id for item in manifests],
        "retain_since": "2026-02-01T00:00:00Z",
        "retain_latest": 1,
        "dry_run": True,
    }
    report = gc_world_segments(tmp_path, **options)
    assert report.deleted_segment_ids == ("segment.old-end-zero-start",)
    assert "segment.invalid" in report.retained_segment_ids
    assert "segment.numeric" in report.retained_segment_ids
    assert "segment.zero-end-old-start" in report.retained_segment_ids
    numeric_manifest = next(item for item in manifests if item.segment_id == "segment.numeric")
    assert type(numeric_manifest.time_end) is int
    assert numeric_manifest.time_end == 1_700_000_000
    zero_end_manifest = next(
        item for item in manifests if item.segment_id == "segment.zero-end-old-start"
    )
    assert type(zero_end_manifest.time_end) is int
    assert zero_end_manifest.time_end == 0
    original = segments.parse_datetime_utc

    def parse_with_programmer_failure(value, *, what):
        if what == "world segment time_end":
            raise AssertionError("time parser implementation failed")
        return original(value, what=what)

    monkeypatch.setattr(segments, "parse_datetime_utc", parse_with_programmer_failure)
    with pytest.raises(AssertionError, match="time parser implementation failed"):
        gc_world_segments(tmp_path, **options)
