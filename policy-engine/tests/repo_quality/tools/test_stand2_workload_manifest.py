from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest
from _helpers.stand2_workload_manifest import build_stand2_workload_fixture as _build

from tools.quality.testing.runtime_workload import (
    RuntimeWorkloadError,
    canonical_json_bytes,
    verify_runtime_workload_receipt,
    workload_sha256,
)
from tools.quality.testing.stand2_workload_manifest import (
    MANIFEST_SCHEMA,
    WorkloadManifestError,
    verify_workload_manifest,
)


def _json(value: object) -> bytes:
    return canonical_json_bytes(value)


def test_manifest_recomputes_receipt_and_source_hashes(tmp_path: Path) -> None:
    profile_root, source_root, digest = _build(tmp_path)
    verified = verify_workload_manifest(
        profile_root,
        profile_root / "runtime-workload-manifest.json",
        expected_digest=digest,
        source_root=source_root,
    )
    assert verified.workload_digest == digest
    assert verified.python_selected_node_ids == ("tests/test_policy.py::test_policy",)
    assert (
        dict(verified.python_source_hashes)["tests/test_policy.py"]
        == dict(verified.selected_source_hashes)["tests/test_policy.py"]
    )
    assert verified.vitest_case_ids[0].startswith('["unit","src/policy.test.tsx",')
    assert verified.totals["total_selected_cases"] == 2


def test_wrong_digest_and_changed_source_are_rejected(tmp_path: Path) -> None:
    profile_root, source_root, digest = _build(tmp_path)
    manifest = profile_root / "runtime-workload-manifest.json"
    with pytest.raises(WorkloadManifestError, match="caller expected digest"):
        verify_workload_manifest(profile_root, manifest, expected_digest="sha256:" + "0" * 64)
    (source_root / "tests/test_policy.py").write_text("def test_policy(): pass  # changed\n")
    with pytest.raises(WorkloadManifestError, match="source bytes changed"):
        verify_workload_manifest(
            profile_root, manifest, expected_digest=digest, source_root=source_root
        )


def test_rehashed_sidecar_with_corrupt_receipt_digest_is_rejected(tmp_path: Path) -> None:
    profile_root, _, _ = _build(tmp_path)
    manifest = profile_root / "runtime-workload-manifest.json"
    envelope = json.loads(manifest.read_text(encoding="utf-8"))
    sidecar_path = profile_root / "python-receipt.json.gz"
    receipt = json.loads(gzip.decompress(sidecar_path.read_bytes()))
    receipt["receipt_digest"] = "sha256:" + "0" * 64
    sidecar = gzip.compress(_json(receipt) + b"\n", mtime=0)
    sidecar_path.write_bytes(sidecar)
    envelope["sidecar_sha256"] = workload_sha256(sidecar)
    manifest.write_bytes(_json(envelope) + b"\n")

    with pytest.raises(WorkloadManifestError, match="pytest receipt did not verify"):
        verify_workload_manifest(profile_root, manifest)


def test_receipt_rejects_boolean_exit_status_even_with_recomputed_receipt_digest(
    tmp_path: Path,
) -> None:
    profile_root, _, _ = _build(tmp_path)
    receipt_path = profile_root / "python-receipt.json.gz"
    receipt = json.loads(gzip.decompress(receipt_path.read_bytes()))
    receipt["pytest_exit_status"] = False
    unsigned = {key: value for key, value in receipt.items() if key != "receipt_digest"}
    receipt["receipt_digest"] = workload_sha256(_json(unsigned))

    with pytest.raises(RuntimeWorkloadError, match="clean collect-only"):
        verify_runtime_workload_receipt(_json(receipt) + b"\n")


def test_manifest_rejects_bool_and_float_coercions(tmp_path: Path) -> None:
    mutations = (
        (
            "python-exit-bool",
            lambda value: value["collection"]["python"].update(pytest_exit_status=False),
        ),
        (
            "vitest-run-bool",
            lambda value: value["collection"]["vitest"].update(independent_runs=True),
        ),
        (
            "vitest-match-int",
            lambda value: value["collection"]["vitest"].update(identities_match=1),
        ),
        (
            "vitest-exit-bool",
            lambda value: value["collection"]["vitest"].update(exit_statuses=[False, 0]),
        ),
        ("manifest-total-bool", lambda value: value["totals"].update(selected_pytest_cases=False)),
        (
            "identity-count-bool",
            lambda value: value["identity"].update(python_selected_node_count=True),
        ),
        ("identity-count-float", lambda value: value["identity"].update(vitest_case_count=1.0)),
        ("revision-length-41", lambda value: value["identity"].update(source_revision="a" * 41)),
    )
    for name, mutate in mutations:
        case_root = tmp_path / name
        case_root.mkdir()
        profile_root, _, _ = _build(case_root)
        manifest = profile_root / "runtime-workload-manifest.json"
        envelope = json.loads(manifest.read_text(encoding="utf-8"))
        mutate(envelope)
        envelope["workload_digest"] = workload_sha256(_json(envelope["identity"]))
        manifest.write_bytes(_json(envelope) + b"\n")
        with pytest.raises(WorkloadManifestError):
            verify_workload_manifest(profile_root, manifest)


def test_git_sha256_revision_width_is_accepted(tmp_path: Path) -> None:
    profile_root, _, _ = _build(tmp_path)
    manifest = profile_root / "runtime-workload-manifest.json"
    envelope = json.loads(manifest.read_text(encoding="utf-8"))
    envelope["identity"]["source_revision"] = "a" * 64
    envelope["workload_digest"] = workload_sha256(_json(envelope["identity"]))
    manifest.write_bytes(_json(envelope) + b"\n")

    verified = verify_workload_manifest(profile_root, manifest)
    assert verified.source_revision == "a" * 64


def test_symlink_and_duplicate_key_envelope_are_rejected(tmp_path: Path) -> None:
    profile_root, _, _ = _build(tmp_path)
    manifest = profile_root / "runtime-workload-manifest.json"
    alias = profile_root / "manifest-alias.json"
    alias.symlink_to(manifest)
    with pytest.raises(WorkloadManifestError, match="canonical regular file"):
        verify_workload_manifest(profile_root, alias)
    manifest.write_text(
        '{"schema_version":"invalid","schema_version":"' + MANIFEST_SCHEMA + '"}\n',
        encoding="utf-8",
    )
    with pytest.raises(WorkloadManifestError, match="JSON is invalid or noncanonical"):
        verify_workload_manifest(profile_root, manifest)
