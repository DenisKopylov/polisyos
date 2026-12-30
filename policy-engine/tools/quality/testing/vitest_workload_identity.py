"""Canonical, parameter-preserving identities for selected Vitest cases."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any


class VitestIdentityError(ValueError):
    """A Vitest census is incomplete or has ambiguous case identities."""


def canonical_vitest_cases(
    rows: Iterable[dict[str, Any]],
    *,
    ui_root: Path,
    expected_files: Iterable[str],
) -> list[dict[str, str]]:
    """Return sorted, unique file/test identities from Vitest JSON rows.

    Vitest JSON provides a project's name, source path and fully qualified displayed case name.
    Parameter values must remain in that displayed name (for example through `%j` in a title).
    Repeated identities fail closed: assigning an ordinal would make case identity depend on
    collection order.
    """
    root = Path(ui_root).resolve(strict=True)
    expected = list(expected_files)
    if len(expected) != len(set(expected)):
        raise VitestIdentityError("expected dashboard file list contains duplicates")
    expected_set = set(expected)
    cases: list[dict[str, str]] = []
    identities: set[str] = set()
    observed_files: set[str] = set()

    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise VitestIdentityError(f"Vitest row {index} is not an object")
        raw_file = row.get("file")
        project = row.get("projectName")
        name = row.get("name")
        if not isinstance(raw_file, str) or not Path(raw_file).is_absolute():
            raise VitestIdentityError(f"Vitest row {index} has no absolute file path")
        if not isinstance(project, str) or not project.strip():
            raise VitestIdentityError(f"Vitest row {index} has no project name")
        if not isinstance(name, str) or not name.strip():
            raise VitestIdentityError(f"Vitest row {index} has no full case name")
        path = Path(raw_file)
        lexical_path = Path(os.path.abspath(path))
        try:
            relative = lexical_path.relative_to(root).as_posix()
        except ValueError as exc:
            raise VitestIdentityError(f"Vitest row {index} is outside the dashboard") from exc
        if relative not in expected_set:
            raise VitestIdentityError(
                f"Vitest row {index} is outside the selected file set: {relative}"
            )
        try:
            resolved_path = path.resolve(strict=True)
        except OSError as exc:
            raise VitestIdentityError(f"Vitest row {index} source is unavailable") from exc
        if resolved_path != lexical_path:
            raise VitestIdentityError(f"Vitest row {index} source is not a canonical file")
        path = resolved_path
        if not path.is_file():
            raise VitestIdentityError(f"Vitest row {index} source is not a regular file")

        node_id = json.dumps(
            [project, relative, name], ensure_ascii=False, separators=(",", ":")
        )
        if node_id in identities:
            raise VitestIdentityError(f"duplicate Vitest case identity: {node_id}")
        identities.add(node_id)
        observed_files.add(relative)
        cases.append({"file": relative, "node_id": node_id})

    if observed_files != expected_set:
        missing = sorted(expected_set - observed_files)
        unexpected = sorted(observed_files - expected_set)
        raise VitestIdentityError(
            f"selected dashboard file set mismatch: missing={missing}, unexpected={unexpected}"
        )
    return sorted(cases, key=lambda case: (case["file"], case["node_id"]))


def vitest_identity_digest(cases: Iterable[dict[str, str]]) -> str:
    """Hash canonical JSON identities with stable ordering and encoding."""
    normalized = sorted(
        ({"file": row["file"], "node_id": row["node_id"]} for row in cases),
        key=lambda row: (row["file"], row["node_id"]),
    )
    encoded = json.dumps(
        normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()
