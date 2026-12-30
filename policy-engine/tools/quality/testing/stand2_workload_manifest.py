"""Verify a reproducible Python and Vitest collection manifest for Stand 2."""

from __future__ import annotations

import gzip
import json
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from tools.quality.testing.runtime_workload import (
    RuntimeWorkloadError,
    VerifiedRuntimeWorkloadReceipt,
    canonical_json_bytes,
    parse_canonical_json,
    verify_runtime_workload_receipt,
    workload_sha256,
)
from tools.quality.testing.vitest_workload_identity import (
    VitestIdentityError,
    vitest_identity_digest,
)

MANIFEST_SCHEMA = "policyos.stand2.runtime_workload_manifest.v1"
IDENTITY_SCHEMA = "policyos.stand2.runtime_workload_identity.v1"
PROFILE_SCHEMA = "policyos.runtime_workload_profile.v1"
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_REVISION = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_TOTAL_FIELDS = {
    "candidate_files",
    "excluded_files",
    "selected_python_files",
    "selected_dashboard_files",
    "selected_pytest_cases",
    "selected_vitest_cases",
    "total_selected_cases",
}


class WorkloadManifestError(ValueError):
    """A collected workload manifest is incomplete, unbound, or inconsistent."""


@dataclass(frozen=True, slots=True)
class VerifiedWorkloadManifest:
    """Recomputed collection identity and source bindings for one profile directory."""

    workload_digest: str
    source_revision: str
    identity: Mapping[str, object]
    totals: Mapping[str, int]
    python_selected_node_ids: tuple[str, ...]
    python_source_hashes: tuple[tuple[str, str], ...]
    vitest_case_ids: tuple[str, ...]
    selected_source_hashes: tuple[tuple[str, str], ...]
    manifest_path: Path
    profile_path: Path
    receipt_path: Path


def verify_workload_manifest(
    profile_root: Path,
    manifest_path: Path,
    *,
    expected_digest: str | None = None,
    source_root: Path | None = None,
) -> VerifiedWorkloadManifest:
    """Read, recompute and reconcile a canonical Stand-2 workload manifest.

    Paths inside the envelope are relative to ``profile_root``. The envelope, profile, census
    artifacts and compressed pytest receipt must be regular files under that exact directory.
    ``expected_digest`` is an optional caller cross-check; it never substitutes for recomputation.
    If ``source_root`` is supplied, every selected repository source is read and checked against
    the complete selector-owned hash map.
    """
    root = _canonical_directory(profile_root, "profile root")
    manifest = _canonical_regular_file(manifest_path, "manifest")
    if manifest.parent != root or manifest.name != "runtime-workload-manifest.json":
        raise WorkloadManifestError("manifest must be the canonical file under profile root")
    envelope_bytes = _read(manifest, "manifest")
    envelope = _parse_object(envelope_bytes, "manifest", trailing_newline=True)
    _exact_keys(
        envelope,
        {
            "schema_version",
            "profile_path",
            "sidecar_path",
            "sidecar_sha256",
            "identity",
            "workload_digest",
            "collection",
            "totals",
        },
        "manifest",
    )
    if envelope["schema_version"] != MANIFEST_SCHEMA:
        raise WorkloadManifestError("unsupported manifest schema")
    if envelope["profile_path"] != "profile.json":
        raise WorkloadManifestError("manifest profile path is not the canonical profile")
    if envelope["sidecar_path"] != "python-receipt.json.gz":
        raise WorkloadManifestError("manifest receipt path is not the canonical sidecar")

    profile_path = _profile_file(root, envelope["profile_path"], "profile")
    selectors_path = _profile_file(root, "selectors.json", "selector census")
    selector_source_path = _profile_file(root, "select1011-source.py", "selector source")
    scan_path = _profile_file(root, "scan.json.gz", "universe census")
    python_args_path = _profile_file(root, "python.args", "Python selection")
    dashboard_args_path = _profile_file(root, "dashboard.args", "dashboard selection")
    receipt_path = _profile_file(root, envelope["sidecar_path"], "pytest receipt")

    profile_bytes = _read(profile_path, "profile")
    profile = _parse_object(profile_bytes, "profile", trailing_newline=False)
    selectors_bytes = _read(selectors_path, "selector census")
    selectors = _parse_object(selectors_bytes, "selector census", trailing_newline=False)
    selector_source_bytes = _read(selector_source_path, "selector source")
    try:
        scan_payload = gzip.decompress(_read(scan_path, "universe census"))
    except (OSError, EOFError) as exc:
        raise WorkloadManifestError("universe census gzip is invalid") from exc
    scan = _parse_object(scan_payload, "universe census", trailing_newline=False)
    python_args = _read_args(python_args_path, "Python selection")
    dashboard_args = _read_args(dashboard_args_path, "dashboard selection")
    sidecar = _read(receipt_path, "pytest receipt")

    sidecar_digest = workload_sha256(sidecar)
    if envelope["sidecar_sha256"] != sidecar_digest:
        raise WorkloadManifestError("pytest receipt sidecar digest does not match")
    try:
        receipt = verify_runtime_workload_receipt(gzip.decompress(sidecar))
    except (OSError, EOFError, RuntimeWorkloadError) as exc:
        raise WorkloadManifestError("pytest receipt did not verify") from exc

    python_sources, dashboard_sources, owner_sources = _validate_selector_census(
        selectors=selectors,
        profile=profile,
        scan=scan,
        python_args=python_args,
        dashboard_args=dashboard_args,
        receipt=receipt,
        selector_source_bytes=selector_source_bytes,
    )
    expected_sources = {
        **python_sources,
        **{f"apps/runtime-dashboard/{path}": digest for path, digest in dashboard_sources.items()},
        **owner_sources,
    }
    if len(expected_sources) != len(python_sources) + len(dashboard_sources) + len(owner_sources):
        raise WorkloadManifestError("selected source paths collide across census domains")

    identity = envelope["identity"]
    if not isinstance(identity, dict):
        raise WorkloadManifestError("manifest identity must be an object")
    _validate_identity(
        identity=identity,
        python_files=python_args,
        dashboard_files=dashboard_args,
        owner_files=sorted(owner_sources),
        selected_sources=expected_sources,
        profile_bytes=profile_bytes,
        selectors_bytes=selectors_bytes,
        scan_bytes=_read(scan_path, "universe census"),
        python_args_bytes=_read(python_args_path, "Python selection"),
        dashboard_args_bytes=_read(dashboard_args_path, "dashboard selection"),
        receipt=receipt,
        candidate_count=len(scan),
        excluded_count=len(scan) - len(python_args) - len(dashboard_args),
    )
    digest = workload_sha256(canonical_json_bytes(identity))
    if envelope["workload_digest"] != digest:
        raise WorkloadManifestError("manifest workload digest does not match recomputed identity")
    if expected_digest is not None and expected_digest != digest:
        raise WorkloadManifestError("caller expected digest disagrees with verified manifest")

    totals = _validate_totals(identity["selection_totals"], "identity selection totals")
    envelope_totals = _validate_totals(envelope["totals"], "manifest totals")
    if envelope_totals != totals:
        raise WorkloadManifestError("manifest totals do not match recomputed selection totals")
    _validate_collection(envelope["collection"])
    if source_root is not None:
        _verify_source_files(source_root, expected_sources)

    vitest_cases = identity["vitest_cases"]
    assert isinstance(vitest_cases, list)
    return VerifiedWorkloadManifest(
        workload_digest=digest,
        source_revision=str(identity["source_revision"]),
        identity=identity,
        totals=dict(totals),
        python_selected_node_ids=receipt.selected_node_ids,
        python_source_hashes=receipt.source_hashes,
        vitest_case_ids=tuple(row["node_id"] for row in vitest_cases),
        selected_source_hashes=tuple(sorted(expected_sources.items())),
        manifest_path=manifest,
        profile_path=profile_path,
        receipt_path=receipt_path,
    )


def _canonical_directory(path: Path, label: str) -> Path:
    try:
        absolute = Path(path).absolute()
        resolved = Path(path).resolve(strict=True)
        if absolute != resolved or not resolved.is_dir():
            raise WorkloadManifestError(f"{label} is not a canonical directory")
        return resolved
    except OSError as exc:
        raise WorkloadManifestError(f"{label} is unavailable") from exc


def _canonical_regular_file(path: Path, label: str) -> Path:
    try:
        absolute = Path(path).absolute()
        resolved = Path(path).resolve(strict=True)
        info = resolved.stat()
        if absolute != resolved or not stat.S_ISREG(info.st_mode):
            raise WorkloadManifestError(f"{label} is not a canonical regular file")
        return resolved
    except OSError as exc:
        raise WorkloadManifestError(f"{label} is unavailable") from exc


def _profile_file(root: Path, raw: object, label: str) -> Path:
    if not isinstance(raw, str) or not raw or "\\" in raw:
        raise WorkloadManifestError(f"{label} path is invalid")
    relative = PurePosixPath(raw)
    if (
        relative.is_absolute()
        or relative.as_posix() != raw
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise WorkloadManifestError(f"{label} path escapes the profile root")
    path = _canonical_regular_file(root.joinpath(*relative.parts), label)
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise WorkloadManifestError(f"{label} path escapes the profile root") from exc
    return path


def _read(path: Path, label: str) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise WorkloadManifestError(f"{label} cannot be read") from exc


def _parse_object(
    payload: bytes,
    label: str,
    *,
    trailing_newline: bool | None,
) -> dict[str, Any]:
    try:
        value = parse_canonical_json(payload, label=label, trailing_newline=trailing_newline)
    except RuntimeWorkloadError as exc:
        raise WorkloadManifestError(f"{label} JSON is invalid or noncanonical") from exc
    if not isinstance(value, dict):
        raise WorkloadManifestError(f"{label} must be a JSON object")
    return value


def _exact_keys(value: Mapping[str, object], expected: set[str], label: str) -> None:
    if set(value) != expected:
        raise WorkloadManifestError(f"{label} has unexpected or missing fields")


def _read_args(path: Path, label: str) -> list[str]:
    try:
        raw = path.read_bytes()
        lines = raw.decode("utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise WorkloadManifestError(f"{label} is not UTF-8") from exc
    if not lines or any(not line or line.strip() != line for line in lines):
        raise WorkloadManifestError(f"{label} has empty or noncanonical paths")
    if lines != sorted(set(lines)):
        raise WorkloadManifestError(f"{label} paths are not sorted and unique")
    _validate_relative_paths(lines, label)
    if raw != ("\n".join(lines) + "\n").encode("utf-8"):
        raise WorkloadManifestError(f"{label} is not canonically encoded")
    return lines


def _sha_hex(value: object, label: str) -> str:
    if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
        raise WorkloadManifestError(f"{label} is not a SHA-256 digest")
    return value


def _raw_sha_hex(value: object, label: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise WorkloadManifestError(f"{label} is not a SHA-256 hex value")
    return "sha256:" + value


def _validate_relative_paths(value: object, label: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise WorkloadManifestError(f"{label} must be a path list")
    paths = value
    for path in paths:
        relative = PurePosixPath(path)
        if (
            not path
            or "\\" in path
            or relative.is_absolute()
            or relative.as_posix() != path
            or any(part in {"", ".", ".."} for part in relative.parts)
        ):
            raise WorkloadManifestError(f"{label} contains an unsafe path")
    if paths != sorted(set(paths)):
        raise WorkloadManifestError(f"{label} paths are not sorted and unique")
    return paths


def _validate_selector_census(
    *,
    selectors: dict[str, Any],
    profile: dict[str, Any],
    scan: dict[str, Any],
    python_args: list[str],
    dashboard_args: list[str],
    receipt: VerifiedRuntimeWorkloadReceipt,
    selector_source_bytes: bytes,
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    _exact_keys(
        selectors,
        {
            "selectors",
            "owners",
            "python",
            "dashboard",
            "universe",
            "excluded_count",
            "candidate_count",
            "source_script",
        },
        "selector census",
    )
    _exact_keys(profile, {"schema_version", "files"}, "profile")
    if profile["schema_version"] != PROFILE_SCHEMA:
        raise WorkloadManifestError("profile schema is unsupported")
    owners, python_rows, dashboard_rows = (
        selectors["owners"],
        selectors["python"],
        selectors["dashboard"],
    )
    profile_files = profile["files"]
    if not all(
        isinstance(rows, dict) for rows in (owners, python_rows, dashboard_rows, profile_files)
    ):
        raise WorkloadManifestError("selector census maps are invalid")
    selector_files = selectors["selectors"]
    if not isinstance(selector_files, list):
        raise WorkloadManifestError("selector input list is invalid")
    _validate_relative_paths(selector_files, "selector input files")
    if not isinstance(selectors["universe"], str) or not selectors["universe"]:
        raise WorkloadManifestError("universe census definition is missing")
    _validate_relative_paths(sorted(owners), "owner files")
    if set(python_rows) != set(profile_files) or set(python_rows) != set(python_args):
        raise WorkloadManifestError("Python selector, profile and argument sets disagree")
    if set(dashboard_rows) != set(dashboard_args):
        raise WorkloadManifestError("dashboard selector and argument sets disagree")
    if set(dict(receipt.source_hashes)) != set(python_args):
        raise WorkloadManifestError("pytest receipt source files disagree with Python selection")
    if set(receipt.identity["files"]) != set(python_args):
        raise WorkloadManifestError("pytest receipt file map disagrees with Python selection")
    if receipt.identity.get("deselected_node_ids") != []:
        raise WorkloadManifestError("pytest collection contains deselected profile items")

    python_sources: dict[str, str] = {}
    for path in python_args:
        row = python_rows[path]
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("reasons"), list)
            or not row["reasons"]
            or any(not isinstance(reason, str) or not reason for reason in row["reasons"])
        ):
            raise WorkloadManifestError("Python source selector row is incomplete")
        source_digest = _raw_sha_hex(row.get("sha256"), "Python source hash")
        profiled = profile_files[path]
        if not isinstance(profiled, dict) or profiled != receipt.identity["files"][path].get(
            "profile"
        ):
            raise WorkloadManifestError("Python receipt profile does not match profile artifact")
        if dict(receipt.source_hashes)[path] != source_digest:
            raise WorkloadManifestError("Python receipt source hash disagrees with selector census")
        python_sources[path] = source_digest

    dashboard_sources: dict[str, str] = {}
    for path in dashboard_args:
        row = dashboard_rows[path]
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("reasons"), list)
            or not row["reasons"]
            or any(not isinstance(reason, str) or not reason for reason in row["reasons"])
        ):
            raise WorkloadManifestError("dashboard source selector row is incomplete")
        dashboard_sources[path] = _raw_sha_hex(row.get("sha256"), "dashboard source hash")
    owner_sources: dict[str, str] = {}
    for path, digest in owners.items():
        if not isinstance(path, str):
            raise WorkloadManifestError("owner source path is invalid")
        owner_sources[path] = _raw_sha_hex(digest, "owner source hash")

    if not isinstance(scan, dict) or not scan:
        raise WorkloadManifestError("universe census is empty")
    _validate_relative_paths(sorted(scan), "universe census")
    selected_paths = set(python_args) | {
        f"apps/runtime-dashboard/{path}" for path in dashboard_args
    }
    observed_selected: set[str] = set()
    for path, row in scan.items():
        if not isinstance(path, str) or not isinstance(row, dict):
            raise WorkloadManifestError("universe census row is invalid")
        reason = row.get("reason")
        if (
            not isinstance(reason, list)
            or not reason
            or any(not isinstance(item, str) for item in reason)
        ):
            raise WorkloadManifestError("universe census row has no selection rationale")
        if row.get("selected") is True:
            observed_selected.add(path)
        elif row.get("selected") is not False:
            raise WorkloadManifestError("universe census selection marker is invalid")
    if observed_selected != selected_paths:
        raise WorkloadManifestError("selected file set does not match complete universe census")
    candidate_count = len(scan)
    excluded_count = candidate_count - len(observed_selected)
    if (
        type(selectors["candidate_count"]) is not int
        or type(selectors["excluded_count"]) is not int
        or selectors["candidate_count"] != candidate_count
        or selectors["excluded_count"] != excluded_count
    ):
        raise WorkloadManifestError("universe census denominator does not reconcile")
    source_script_digest = _raw_sha_hex(selectors["source_script"], "selector source script hash")
    if source_script_digest != workload_sha256(selector_source_bytes):
        raise WorkloadManifestError("selector source bytes do not match selector census")
    return python_sources, dashboard_sources, owner_sources


def _validate_identity(
    *,
    identity: dict[str, Any],
    python_files: list[str],
    dashboard_files: list[str],
    owner_files: list[str],
    selected_sources: dict[str, str],
    profile_bytes: bytes,
    selectors_bytes: bytes,
    scan_bytes: bytes,
    python_args_bytes: bytes,
    dashboard_args_bytes: bytes,
    receipt: VerifiedRuntimeWorkloadReceipt,
    candidate_count: int,
    excluded_count: int,
) -> None:
    expected = {
        "schema_version",
        "source_revision",
        "python_files",
        "dashboard_files",
        "owner_files",
        "selected_source_hashes",
        "python_receipt_digest",
        "python_workload_digest",
        "python_selected_node_ids_digest",
        "python_selected_node_count",
        "python_selected_file_count",
        "vitest_cases",
        "vitest_cases_digest",
        "vitest_case_count",
        "profile_digest",
        "selector_digest",
        "universe_digest",
        "python_args_digest",
        "dashboard_args_digest",
        "selection_totals",
    }
    _exact_keys(identity, expected, "manifest identity")
    if identity["schema_version"] != IDENTITY_SCHEMA:
        raise WorkloadManifestError("manifest identity schema is unsupported")
    revision = identity["source_revision"]
    if not isinstance(revision, str) or _REVISION.fullmatch(revision) is None:
        raise WorkloadManifestError("manifest source revision is invalid")
    if _validate_relative_paths(identity["python_files"], "Python files") != python_files:
        raise WorkloadManifestError("manifest Python files do not match selected files")
    if _validate_relative_paths(identity["dashboard_files"], "dashboard files") != dashboard_files:
        raise WorkloadManifestError("manifest dashboard files do not match selected files")
    if _validate_relative_paths(identity["owner_files"], "owner files") != owner_files:
        raise WorkloadManifestError("manifest owner files do not match selected files")
    if identity["selected_source_hashes"] != selected_sources:
        raise WorkloadManifestError("manifest selected source map does not match selector census")
    for field, value in (
        ("profile_digest", profile_bytes),
        ("selector_digest", selectors_bytes),
        ("universe_digest", scan_bytes),
        ("python_args_digest", python_args_bytes),
        ("dashboard_args_digest", dashboard_args_bytes),
    ):
        if identity[field] != workload_sha256(value):
            raise WorkloadManifestError(f"manifest {field} does not match artifact bytes")
    if identity["python_receipt_digest"] != receipt.receipt_digest:
        raise WorkloadManifestError("manifest Python receipt digest does not match sidecar")
    if identity["python_workload_digest"] != receipt.workload_digest:
        raise WorkloadManifestError("manifest Python workload digest does not match sidecar")
    selected_ids_digest = workload_sha256(canonical_json_bytes(list(receipt.selected_node_ids)))
    if (
        identity["python_selected_node_ids_digest"] != selected_ids_digest
        or type(identity["python_selected_node_count"]) is not int
        or identity["python_selected_node_count"] != len(receipt.selected_node_ids)
        or type(identity["python_selected_file_count"]) is not int
        or identity["python_selected_file_count"] != len(python_files)
    ):
        raise WorkloadManifestError("manifest pytest selection totals do not match receipt")

    cases = identity["vitest_cases"]
    if not isinstance(cases, list) or not cases:
        raise WorkloadManifestError("manifest Vitest identities are missing")
    for row in cases:
        if (
            not isinstance(row, dict)
            or set(row) != {"file", "node_id"}
            or not isinstance(row.get("file"), str)
            or not isinstance(row.get("node_id"), str)
        ):
            raise WorkloadManifestError("manifest Vitest identity row is invalid")
    if cases != sorted(cases, key=lambda row: (row.get("file", ""), row.get("node_id", ""))):
        raise WorkloadManifestError("manifest Vitest identities are not in canonical order")
    case_ids: list[str] = []
    case_files: set[str] = set()
    for row in cases:
        file, node_id = row["file"], row["node_id"]
        try:
            parts = json.loads(node_id)
        except json.JSONDecodeError as exc:
            raise WorkloadManifestError("manifest Vitest case ID is not canonical JSON") from exc
        if (
            not isinstance(parts, list)
            or len(parts) != 3
            or any(not isinstance(part, str) or not part for part in parts)
            or parts[1] != file
            or json.dumps(parts, ensure_ascii=False, separators=(",", ":")) != node_id
        ):
            raise WorkloadManifestError("manifest Vitest case ID fields do not reconcile")
        case_files.add(file)
        case_ids.append(node_id)
    if case_files != set(dashboard_files):
        raise WorkloadManifestError("Vitest cases do not cover the selected dashboard files")
    try:
        case_digest = vitest_identity_digest(cases)
    except (KeyError, TypeError, VitestIdentityError) as exc:
        raise WorkloadManifestError("manifest Vitest identity digest cannot be recomputed") from exc
    if (
        identity["vitest_cases_digest"] != case_digest
        or type(identity["vitest_case_count"]) is not int
        or identity["vitest_case_count"] != len(cases)
        or len(set(case_ids)) != len(case_ids)
    ):
        raise WorkloadManifestError("manifest Vitest identities do not reconcile")

    totals = _validate_totals(identity["selection_totals"], "identity selection totals")
    expected_total_cases = len(receipt.selected_node_ids) + len(cases)
    if (
        totals["candidate_files"] != candidate_count
        or totals["excluded_files"] != excluded_count
        or totals["selected_python_files"] != len(python_files)
        or totals["selected_dashboard_files"] != len(dashboard_files)
        or totals["selected_pytest_cases"] != len(receipt.selected_node_ids)
        or totals["selected_vitest_cases"] != len(cases)
        or totals["total_selected_cases"] != expected_total_cases
    ):
        raise WorkloadManifestError("manifest case/file totals do not match reconciled identities")


def _validate_collection(collection: object) -> None:
    if not isinstance(collection, dict) or set(collection) != {"python", "vitest"}:
        raise WorkloadManifestError("manifest collection status is invalid")
    python, vitest = collection["python"], collection["vitest"]
    if (
        not isinstance(python, dict)
        or set(python) != {"collection_status", "execution_status", "pytest_exit_status"}
        or python.get("collection_status") != "complete"
        or python.get("execution_status") != "collect_only_no_execution"
        or type(python.get("pytest_exit_status")) is not int
        or python.get("pytest_exit_status") != 0
    ):
        raise WorkloadManifestError("manifest Python collection was not clean collect-only")
    if (
        not isinstance(vitest, dict)
        or set(vitest) != {"status", "independent_runs", "identities_match", "exit_statuses"}
        or vitest.get("status") != "complete"
        or type(vitest.get("independent_runs")) is not int
        or vitest.get("independent_runs") != 2
        or type(vitest.get("identities_match")) is not bool
        or vitest.get("identities_match") is not True
        or not isinstance(vitest.get("exit_statuses"), list)
        or len(vitest["exit_statuses"]) != 2
        or any(type(status) is not int or status != 0 for status in vitest["exit_statuses"])
    ):
        raise WorkloadManifestError("manifest Vitest collections were not independently reconciled")


def _validate_totals(value: object, label: str) -> dict[str, int]:
    if not isinstance(value, dict) or set(value) != _TOTAL_FIELDS:
        raise WorkloadManifestError(f"{label} are invalid")
    if any(type(count) is not int or count < 0 for count in value.values()):
        raise WorkloadManifestError(f"{label} must be nonnegative integers")
    return value


def _verify_source_files(source_root: Path, source_hashes: Mapping[str, str]) -> None:
    root = _canonical_directory(source_root, "source root")
    for relative, expected in source_hashes.items():
        try:
            path = _canonical_regular_file(root.joinpath(*PurePosixPath(relative).parts), relative)
            path.relative_to(root)
        except (ValueError, WorkloadManifestError) as exc:
            raise WorkloadManifestError(
                f"selected source path escapes or is unavailable: {relative}"
            ) from exc
        if workload_sha256(_read(path, relative)) != expected:
            raise WorkloadManifestError(f"selected source bytes changed: {relative}")
