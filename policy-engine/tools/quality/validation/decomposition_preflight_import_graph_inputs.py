"""Selected-source inventory and provenance for import-cycle gate runs."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


class SourcePathLabeler(Protocol):
    """Render a selected path using the caller's repository boundary."""

    def __call__(self, path: Path, *, repo_root: Path | None = None) -> str: ...


class SourceModuleResolver(Protocol):
    """Resolve a source path to the module identity used by the graph."""

    def __call__(self, path: Path, *, repo_root: Path | None = None) -> str: ...


class SourceBytesReader(Protocol):
    """Read the exact bytes that the source inventory will hash and parse."""

    def __call__(self, path: Path) -> bytes: ...


@dataclass(frozen=True)
class _ImportSourceSnapshot:
    """One immutable observation of the files selected for import-cycle analysis."""

    module_paths: dict[str, Path]
    trees: dict[str, ast.Module]
    input_manifest: tuple[dict[str, Any], ...]
    discovery_errors: tuple[dict[str, Any], ...]
    repo_root: Path | None = None


def collect_import_graph_source_snapshot(
    *,
    repo_root: Path | None,
    roots: Sequence[Path],
    path_labeler: SourcePathLabeler,
    module_fqn: SourceModuleResolver,
    read_source_bytes: SourceBytesReader,
) -> _ImportSourceSnapshot:
    """Enumerate, read, identify, and parse every selected Python source file.

    Args:
        repo_root: Optional root used to label and identify source files.
        roots: The exact source directories selected by the calling gate.
        path_labeler: Caller-owned lexical path-label function.
        module_fqn: Caller-owned source-to-module identity function.
        read_source_bytes: Reader whose returned bytes are hashed and parsed.

    Returns:
        The selected module paths, successfully parsed trees, full manifest,
        discovered failures, and repository-root context.
    """
    module_paths: dict[str, Path] = {}
    trees: dict[str, ast.Module] = {}
    manifest: list[dict[str, Any]] = []
    discovery_errors: list[dict[str, Any]] = []

    def record_walk_error(error: OSError, *, root: Path) -> None:
        filename = Path(error.filename) if error.filename else root
        discovery_errors.append(
            {
                "path": path_labeler(filename, repo_root=repo_root),
                "outcome": "discovery_error",
                "error_type": type(error).__name__,
                "error": error.strerror or str(error),
            }
        )

    for root in roots:
        if not root.is_dir():
            discovery_errors.append(
                {
                    "path": path_labeler(root, repo_root=repo_root),
                    "outcome": "root_unavailable",
                    "error_type": "FileNotFoundError",
                    "error": "selected import root is absent or is not a directory",
                }
            )
            continue

        def onerror(error: OSError, *, selected_root: Path = root) -> None:
            record_walk_error(error, root=selected_root)

        for directory, dirnames, filenames in os.walk(root, onerror=onerror):
            dirnames[:] = sorted(name for name in dirnames if name != "__pycache__")
            for filename in sorted(filenames):
                if Path(filename).suffix != ".py":
                    continue
                path = Path(directory) / filename
                label = path_labeler(path, repo_root=repo_root)
                try:
                    if not stat.S_ISREG(path.stat().st_mode):
                        continue
                except OSError as error:
                    discovery_errors.append(
                        {
                            "path": label,
                            "outcome": "stat_error",
                            "error_type": type(error).__name__,
                            "error": error.strerror or str(error),
                        }
                    )
                    continue
                try:
                    raw = read_source_bytes(path)
                except OSError as error:
                    manifest.append(
                        {
                            "path": label,
                            "sha256": None,
                            "outcome": "read_error",
                            "error_type": type(error).__name__,
                            "error": error.strerror or str(error),
                        }
                    )
                    continue
                digest = hashlib.sha256(raw).hexdigest()
                try:
                    module = module_fqn(path, repo_root=repo_root)
                except (OSError, ValueError) as error:
                    manifest.append(
                        {
                            "path": label,
                            "sha256": digest,
                            "outcome": "identity_error",
                            "error_type": type(error).__name__,
                            "error": str(error),
                        }
                    )
                    continue
                if module in module_paths:
                    manifest.append(
                        {
                            "path": label,
                            "sha256": digest,
                            "outcome": "duplicate_module_identity",
                            "module": module,
                            "error_type": "ValueError",
                            "error": f"selected source maps to existing module {module}",
                        }
                    )
                    continue
                module_paths[module] = path
                try:
                    text = raw.decode("utf-8", errors="strict")
                except UnicodeDecodeError as error:
                    manifest.append(
                        {
                            "path": label,
                            "sha256": digest,
                            "outcome": "decode_error",
                            "encoding": "utf-8",
                            "start": error.start,
                            "end": error.end,
                            "error": error.reason,
                        }
                    )
                    continue
                try:
                    tree = ast.parse(text, filename=label)
                except SyntaxError as error:
                    manifest.append(
                        {
                            "path": label,
                            "sha256": digest,
                            "outcome": "parse_error",
                            "error_type": type(error).__name__,
                            "line": error.lineno,
                            "offset": error.offset,
                            "error": error.msg,
                        }
                    )
                    continue
                except (ValueError, RecursionError) as error:
                    manifest.append(
                        {
                            "path": label,
                            "sha256": digest,
                            "outcome": "parse_error",
                            "error_type": type(error).__name__,
                            "error": str(error),
                        }
                    )
                    continue
                trees[module] = tree
                manifest.append({"path": label, "sha256": digest, "outcome": "parsed"})

    manifest.sort(key=lambda item: str(item["path"]))
    discovery_errors.sort(key=lambda item: (str(item["path"]), str(item["outcome"])))
    return _ImportSourceSnapshot(
        module_paths=module_paths,
        trees=trees,
        input_manifest=tuple(manifest),
        discovery_errors=tuple(discovery_errors),
        repo_root=repo_root,
    )


def import_graph_source_errors(
    snapshot: _ImportSourceSnapshot,
) -> list[dict[str, Any]]:
    """Return discovery and selected-file errors without hiding their outcomes."""
    errors = [dict(item) for item in snapshot.discovery_errors]
    errors.extend(dict(item) for item in snapshot.input_manifest if item["outcome"] != "parsed")
    return errors


class ImportGraphBuilder(Protocol):
    """Build a graph from the supplied input snapshot."""

    def __call__(
        self,
        *,
        runtime_only: bool = False,
        source_snapshot: _ImportSourceSnapshot | None = None,
        allow_incomplete: bool = False,
    ) -> Mapping[str, Any]: ...


def build_import_graph_input_receipt(
    snapshot: _ImportSourceSnapshot,
    *,
    roots: Sequence[Path],
    repo_root: Path | None,
    path_labeler: SourcePathLabeler,
    graph_builder: ImportGraphBuilder,
) -> dict[str, Any]:
    """Build the complete, content-bound receipt for a deciding cycle-gate run.

    Args:
        snapshot: The source files and failures observed by the gate.
        roots: Exact source roots selected by the gate.
        repo_root: Optional root used to produce stable path labels.
        path_labeler: Caller-owned lexical path-label function.
        graph_builder: Gate-owned AST and runtime graph collector.

    Returns:
        A receipt that carries selector, content hashes, coverage, and both graphs.
    """
    selector = {
        "roots": [path_labeler(root, repo_root=repo_root) for root in roots],
        "recursive": True,
        "filename_suffix": ".py",
        "regular_files_only": True,
        "symlink_file_policy": "follow-target",
        "follow_symlink_directories": False,
        "excluded_directory_names": ["__pycache__"],
        "encoding": "utf-8-strict",
        "parser": "ast.parse",
    }
    inputs = [dict(item) for item in snapshot.input_manifest]
    discovery_errors = [dict(item) for item in snapshot.discovery_errors]
    hashed_payload = {
        "selector": selector,
        "input_manifest": inputs,
        "discovery_errors": discovery_errors,
    }
    manifest_hash = hashlib.sha256(
        json.dumps(
            hashed_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    counts: dict[str, int] = {}
    for item in inputs:
        outcome = str(item["outcome"])
        counts[outcome] = counts.get(outcome, 0) + 1
    errors = import_graph_source_errors(snapshot)
    full_graph = graph_builder(source_snapshot=snapshot, allow_incomplete=True)
    eager_graph = graph_builder(
        runtime_only=True,
        source_snapshot=snapshot,
        allow_incomplete=True,
    )
    return {
        "selector": selector,
        "selected_count": len(inputs),
        "outcome_counts": dict(sorted(counts.items())),
        "discovery_errors": discovery_errors,
        "input_manifest_sha256": manifest_hash,
        "input_manifest": inputs,
        "coverage_status": "complete" if not errors else "partial",
        "observed_graphs": {
            "full_ast": {
                "module_count": full_graph["module_count"],
                "edge_count": full_graph["edge_count"],
                "cycles": full_graph["cycles"],
            },
            "module_initialization": {
                "module_count": eager_graph["module_count"],
                "edge_count": eager_graph["edge_count"],
                "cycles": eager_graph["cycles"],
                "dispatch_resolution": eager_graph["dispatch_resolution"],
            },
        },
    }
