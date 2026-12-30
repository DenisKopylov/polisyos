"""Reusable synthetic census inputs for Stand-2 runtime binding tests."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any

from tools.quality.testing.runtime_workload import canonical_json_bytes, workload_sha256
from tools.quality.testing.stand2_workload_manifest import (
    IDENTITY_SCHEMA,
    MANIFEST_SCHEMA,
    PROFILE_SCHEMA,
)
from tools.quality.testing.vitest_workload_identity import vitest_identity_digest


def _json(value: object) -> bytes:
    return canonical_json_bytes(value)


def build_stand2_workload_fixture(root: Path) -> tuple[Path, Path, str]:
    profile_root = root / "profile"
    source_root = root / "checkout"
    profile_root.mkdir()
    payloads = {
        "tests/test_policy.py": b"def test_policy(): pass\n",
        "apps/runtime-dashboard/src/policy.test.tsx": b"it('policy', () => {})\n",
        "src/policy.py": b"def policy(): return True\n",
    }
    for name, payload in payloads.items():
        path = source_root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    hashes = {name: workload_sha256(payload) for name, payload in payloads.items()}
    py_file = "tests/test_policy.py"
    ui_file = "src/policy.test.tsx"
    profile_fields = {
        "backend": "local fixture",
        "schema": "isolated",
        "shared_state": "tmp_path",
        "cas": "not declared",
        "seed": "fixed",
        "outcome": "assertions hold",
    }
    profile_bytes = _json({"schema_version": PROFILE_SCHEMA, "files": {py_file: profile_fields}})
    selector_source = b"selector source\n"
    selectors = {
        "selectors": [],
        "owners": {"src/policy.py": hashes["src/policy.py"][7:]},
        "python": {py_file: {"sha256": hashes[py_file][7:], "reasons": ["explicit"]}},
        "dashboard": {
            ui_file: {
                "sha256": hashes[f"apps/runtime-dashboard/{ui_file}"][7:],
                "reasons": ["surface"],
            }
        },
        "universe": "exact source census",
        "excluded_count": 0,
        "candidate_count": 2,
        "source_script": workload_sha256(selector_source)[7:],
    }
    selectors_bytes = _json(selectors)
    scan_bytes = _json(
        {
            f"apps/runtime-dashboard/{ui_file}": {"selected": True, "reason": ["surface"]},
            py_file: {"selected": True, "reason": ["explicit"]},
        }
    )
    scan_gzip = gzip.compress(scan_bytes, mtime=0)
    python_args = (py_file + "\n").encode()
    dashboard_args = (ui_file + "\n").encode()
    for name, data in (
        ("profile.json", profile_bytes),
        ("select1011-source.py", selector_source),
        ("selectors.json", selectors_bytes),
        ("scan.json.gz", scan_gzip),
        ("python.args", python_args),
        ("dashboard.args", dashboard_args),
    ):
        (profile_root / name).write_bytes(data)

    node_id = py_file + "::test_policy"
    receipt_identity = {
        "schema_version": "policyos.runtime_workload_identity.v1",
        "profile": {
            "path": str(profile_root / "profile.json"),
            "sha256": workload_sha256(profile_bytes),
            "schema_version": PROFILE_SCHEMA,
        },
        "files": {
            py_file: {
                "source_sha256": hashes[py_file],
                "profile": profile_fields,
                "node_ids": [node_id],
                "selected_node_ids": [node_id],
                "deselected_node_ids": [],
            }
        },
        "items": [{"node_id": node_id, "disposition": "selected"}],
        "pre_selection_node_ids": [node_id],
        "post_selection_node_ids": [node_id],
        "selected_node_ids": [node_id],
        "deselected_node_ids": [],
        "errors": [],
    }
    receipt: dict[str, Any] = {
        "schema_version": "policyos.runtime_workload_receipt.v1",
        "collection_status": "complete",
        "execution_status": "collect_only_no_execution",
        "pytest_exit_status": 0,
        "identity": receipt_identity,
        "workload_digest": workload_sha256(_json(receipt_identity)),
        "execution_items": [{"node_id": node_id, "status": "not_executed_collect_only"}],
        "phase_reports": [],
        "errors": [],
    }
    receipt["receipt_digest"] = workload_sha256(_json(receipt))
    sidecar = gzip.compress(_json(receipt) + b"\n", mtime=0)
    (profile_root / "python-receipt.json.gz").write_bytes(sidecar)

    case_name = "policy > preserves a scoped refusal"
    case_id = json.dumps(["unit", ui_file, case_name], ensure_ascii=False, separators=(",", ":"))
    cases = [{"file": ui_file, "node_id": case_id}]
    totals = {
        "candidate_files": 2,
        "excluded_files": 0,
        "selected_python_files": 1,
        "selected_dashboard_files": 1,
        "selected_pytest_cases": 1,
        "selected_vitest_cases": 1,
        "total_selected_cases": 2,
    }
    identity = {
        "schema_version": IDENTITY_SCHEMA,
        "source_revision": "a" * 40,
        "python_files": [py_file],
        "dashboard_files": [ui_file],
        "owner_files": ["src/policy.py"],
        "selected_source_hashes": hashes,
        "python_receipt_digest": receipt["receipt_digest"],
        "python_workload_digest": receipt["workload_digest"],
        "python_selected_node_ids_digest": workload_sha256(_json([node_id])),
        "python_selected_node_count": 1,
        "python_selected_file_count": 1,
        "vitest_cases": cases,
        "vitest_cases_digest": vitest_identity_digest(cases),
        "vitest_case_count": 1,
        "profile_digest": workload_sha256(profile_bytes),
        "selector_digest": workload_sha256(selectors_bytes),
        "universe_digest": workload_sha256(scan_gzip),
        "python_args_digest": workload_sha256(python_args),
        "dashboard_args_digest": workload_sha256(dashboard_args),
        "selection_totals": totals,
    }
    digest = workload_sha256(_json(identity))
    envelope = {
        "schema_version": MANIFEST_SCHEMA,
        "profile_path": "profile.json",
        "sidecar_path": "python-receipt.json.gz",
        "sidecar_sha256": workload_sha256(sidecar),
        "identity": identity,
        "workload_digest": digest,
        "collection": {
            "python": {
                "collection_status": "complete",
                "execution_status": "collect_only_no_execution",
                "pytest_exit_status": 0,
            },
            "vitest": {
                "status": "complete",
                "independent_runs": 2,
                "identities_match": True,
                "exit_statuses": [0, 0],
            },
        },
        "totals": totals,
    }
    manifest = profile_root / "runtime-workload-manifest.json"
    manifest.write_bytes(_json(envelope) + b"\n")
    return profile_root, source_root, digest
