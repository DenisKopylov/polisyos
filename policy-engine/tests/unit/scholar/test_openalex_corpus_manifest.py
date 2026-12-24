from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

FIXTURE_ROOT = Path(__file__).parents[2] / "fixtures" / "scholar" / "openalex"
MANIFEST_PATH = FIXTURE_ROOT / "local_corpus_manifest.json"


def _manifest_digest(value: dict[str, Any]) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _load_manifest() -> dict[str, Any]:
    value = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _coverage_counts(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "rows": len(rows),
        "by_scope": dict(sorted(Counter(row["scope_id"] for row in rows).items())),
        "by_language": dict(sorted(Counter(row["language"] for row in rows).items())),
        "by_source_role": dict(sorted(Counter(row["source_role"] for row in rows).items())),
    }


def test_openalex_manifest_names_every_fixed_snapshot_result() -> None:
    manifest = _load_manifest()
    snapshot_files = manifest["snapshot_files"]
    listed_paths = {item["fixture_ref"] for item in snapshot_files}
    actual_paths = {
        path.relative_to(FIXTURE_ROOT.parents[2].parent).as_posix()
        for path in FIXTURE_ROOT.glob("*.json")
        if path != MANIFEST_PATH
    }
    assert listed_paths == actual_paths

    actual_records: dict[str, dict[str, Any]] = {}
    for entry in snapshot_files:
        fixture_path = FIXTURE_ROOT.parents[2].parent / entry["fixture_ref"]
        content = fixture_path.read_bytes()
        assert entry["sha256"] == f"sha256:{hashlib.sha256(content).hexdigest()}"
        payload = json.loads(content)
        results = payload["results"]
        assert entry["result_count"] == len(results)
        actual_records.update({record["id"]: record for record in results})

    rows = manifest["rows"]
    manifest_work_refs = [row["work_ref"] for row in rows]
    assert Counter(manifest_work_refs) == Counter(actual_records.keys())
    for row in rows:
        encoded = json.dumps(
            actual_records[row["work_ref"]],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        assert row["work_record_sha256"] == f"sha256:{hashlib.sha256(encoded).hexdigest()}"
    assert len(manifest_work_refs) == len(set(manifest_work_refs))
    assert all(row["split"] == "development_fixture" for row in rows)
    assert all(row["publication_group_id"] for row in rows)
    assert all(row["source_role"] == "not_established" for row in rows)
    assert all(row["annotation_basis"] for row in rows)
    assert manifest["coverage"]["counts"] == _coverage_counts(rows)

    split_by_group: dict[str, set[str]] = {}
    for row in rows:
        split_by_group.setdefault(row["publication_group_id"], set()).add(row["split"])
    assert all(len(splits) == 1 for splits in split_by_group.values())
    assert manifest["independent_annotator"] == "not_established"
    assert manifest["holdout"]["status"] == "not_established"
    assert manifest["thresholds"]["status"] == "not_established"
    assert manifest["representativeness_claim"].startswith("none;")


def test_openalex_manifest_changes_when_row_or_primary_annotation_changes() -> None:
    manifest = _load_manifest()
    original_digest = _manifest_digest(manifest)

    without_row = json.loads(json.dumps(manifest))
    without_row["rows"].pop()
    without_row["coverage"]["counts"] = _coverage_counts(without_row["rows"])
    assert _manifest_digest(without_row) != original_digest
    assert without_row["coverage"]["counts"] != manifest["coverage"]["counts"]

    relabeled = json.loads(json.dumps(manifest))
    relabeled["rows"][0]["source_role"] = "primary"
    relabeled["coverage"]["counts"] = _coverage_counts(relabeled["rows"])
    assert _manifest_digest(relabeled) != original_digest
    assert relabeled["coverage"]["counts"] != manifest["coverage"]["counts"]
    assert relabeled["rows"][0]["work_ref"] == manifest["rows"][0]["work_ref"]
