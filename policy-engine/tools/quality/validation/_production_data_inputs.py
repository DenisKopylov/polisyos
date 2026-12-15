"""Inventory the named input bytes of one explicitly selected deployment."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from polisyos.runtime.http.services.control.production_data import PRODUCTION_DATA_MANIFEST_NAME
from polisyos.runtime.quality.production_data_paths import (
    bundle_checksum_path,
    normalized_sha256,
    relative_input_path,
)
from tools.lib.fs import (
    admitted_file_digest,
    admitted_is_dir,
    admitted_is_file,
    admitted_read_bytes,
    measure_file_reads,
    measured_read_bytes,
)

_SCHEMA = "policyos.production_data_inputs.v1"


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    if len(dict(items)) != len(items):
        raise ValueError("duplicate JSON key")
    return dict(items)


def _relative(name: object) -> Path:
    path = relative_input_path(name)
    if path is None:
        raise ValueError("noncanonical relative input name")
    return path


def _observe(root: Path, base: Path, name: str, checksum: object) -> dict[str, Any]:
    path = base / _relative(name)
    fact: dict[str, Any] = {"path": str(path.relative_to(root)), "declared_sha256": checksum}
    try:
        if not admitted_is_file(path, root) or not admitted_is_file(path, base):
            return {**fact, "status": "missing_or_not_regular"}
        before = path.stat()
        _, digest = admitted_file_digest(path, root)
        after = path.stat()
        if (before.st_dev, before.st_ino, before.st_size, before.st_ctime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_ctime_ns,
        ):
            return {**fact, "status": "changed_during_read"}
        observed = "sha256:" + digest
        expected = normalized_sha256(checksum)
        return {
            **fact,
            "size_bytes": after.st_size,
            "sha256": observed,
            "status": "observed" if checksum is None or expected == observed else "digest_mismatch",
        }
    except (OSError, RuntimeError, ValueError) as exc:
        return {**fact, "status": "unreadable", "reason": type(exc).__name__}


def _bundle(root: Path, row: object) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise ValueError("invalid bundle")
    base = root / _relative(row.get("path"))
    required = row.get("required_files")
    checksums = row.get("artifact_checksums", {})
    if (
        not isinstance(row.get("version_id"), str)
        or not row["version_id"].strip()
        or not isinstance(required, list)
        or not required
        or not all(isinstance(name, str) for name in required)
        or len(set(required)) != len(required)
        or not isinstance(checksums, dict)
        or any(not isinstance(value, str) for value in checksums.values())
    ):
        raise ValueError("invalid input version or file declarations")
    normalized_checksums: dict[str, str] = {}
    for key, digest in checksums.items():
        candidate = bundle_checksum_path(root, base, key)
        if candidate is None:
            raise ValueError("unsafe checksum path")
        relative = str(candidate.relative_to(base))
        if relative in normalized_checksums:
            raise ValueError("multiple checksum keys for the same input")
        normalized_checksums[relative] = digest
    checksums = normalized_checksums
    selectors: dict[str, str] = {}
    for key, value in row.items():
        if not key.endswith(("_dir", "_path")):
            continue
        target = root / _relative(value)
        if not target.is_relative_to(base):
            raise ValueError(f"{key} is outside its declared bundle")
        if key.endswith("_dir") or key == "component_path":
            if not admitted_is_dir(target, root) or not admitted_is_dir(target, base):
                raise ValueError(f"missing selected directory: {key}")
        elif str(target.relative_to(base)) not in set(required).union(checksums):
            raise ValueError(f"{key} is outside the declared file set")
        selectors[key] = value
    files = [
        {**_observe(root, base, name, checksums.get(name)), "required": name in required}
        for name in sorted(set(required).union(checksums))
    ]
    return {
        "declaration": {**row, "required_files": sorted(required)},
        "selectors": selectors,
        "supply": {
            "declared_producer": row.get("producer"),
            "declared_origin": row.get("origin"),
            "declared_license": row.get("license"),
            "acquisition_rights": "not_established",
        },
        "files": files,
        "status": "observed" if all(f["status"] == "observed" for f in files) else "limited",
    }


def inspect_inputs(root: Path, *, compare: Path | None = None) -> dict[str, Any]:
    """Reopen each named release input and localize changes to its consuming bundle.

    Args:
        root: Explicit production data directory, never inferred from the checkout.
        compare: Prior observed inventory for the expected release, if supplied.

    Returns:
        Non-authoritative observations and the actual filesystem read boundary.
    """
    bundles: dict[str, Any] = {}
    report: dict[str, Any] = {
        "schema_version": _SCHEMA,
        "root": str(root.absolute()),
        "authority_eligible": False,
        "status": "unrun",
        "bundles": bundles,
        "unresolved_by_construction": [
            "Producer and rights declarations are unverified. File identity grants no rights.",
            "Files outside required_files and artifact_checksums, payload schema and method execution.",
        ],
    }
    with measure_file_reads(root) as reads:
        try:
            path = root / PRODUCTION_DATA_MANIFEST_NAME
            if not admitted_is_file(path, root):
                raise ValueError("missing root manifest")
            manifest = json.loads(admitted_read_bytes(path, root), object_pairs_hook=_unique)
            if (
                not isinstance(manifest, dict)
                or not isinstance(manifest.get("bundles"), dict)
                or not manifest["bundles"]
            ):
                raise ValueError("missing bundles")
            if (
                manifest.get("schema_version") != "1.0"
                or manifest.get("kind") != "policyos.production_data_root"
            ):
                raise ValueError("unsupported root manifest")
            report["manifest"] = {k: v for k, v in manifest.items() if k != "bundles"}
            for role, row in sorted(manifest["bundles"].items()):
                try:
                    bundles[role] = _bundle(root, row)
                except (OSError, RuntimeError, ValueError) as exc:
                    bundles[role] = {"status": "limited", "reason": str(exc)}
            if compare is not None:
                prior = json.loads(measured_read_bytes(compare), object_pairs_hook=_unique)
                if (
                    not isinstance(prior, dict)
                    or prior.get("schema_version") != _SCHEMA
                    or prior.get("status") != "observed"
                    or not isinstance(prior.get("bundles"), dict)
                    or prior.get("manifest") != report["manifest"]
                ):
                    raise ValueError("incompatible reference inventory or root version")
                expected = prior["bundles"]
                for role in sorted(set(expected).union(bundles)):
                    current = bundles.setdefault(
                        role, {"status": "limited", "reason": "removed bundle"}
                    )
                    if expected.get(role) != current:
                        current.update(status="limited", differs_from_reference=True)
            report["status"] = (
                "observed"
                if all(item["status"] == "observed" for item in bundles.values())
                else "limited"
            )
        except (ValueError, OSError, RuntimeError) as exc:
            report["reason"] = str(exc)
        report["measurement"] = reads.snapshot(complete_verdict=report["status"] != "unrun")
    return report
