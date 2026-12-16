"""Capture content-bound parent and child inputs for diagnostic pytest attempts.

These records help a caller reconcile an attempt. They do not attest scientific
validity or publication authority.
"""

from __future__ import annotations

import hashlib
import importlib.metadata as metadata
import inspect
import json
import os
import platform
import subprocess
import sys
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import pytest

SCHEMA_VERSION = "policyos.pytest_attempt_identity.v1"
_MAX_FILE_BYTES = 4 * 1024 * 1024
_MAX_TOTAL_BYTES = 32 * 1024 * 1024
_MAX_PATHS = 8192
_MAX_DISTRIBUTIONS = 4096
_CONFIG_NAMES = ("pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg")
_CONFTEXT_NAME = "conftest.py"
_LOCK_NAMES = (
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "requirements.txt",
    "requirements-dev.txt",
    "pnpm-lock.yaml",
    "package-lock.json",
)
_SECRET_OPTIONS = ("--password", "--secret", "--token", "--api-key", "--auth", "--credential")


def _sha(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _digest(value: Mapping[str, Any]) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return _sha(raw.encode("utf-8"))


def _seal(value: dict[str, Any]) -> dict[str, Any]:
    result = dict(value)
    result["identity_sha256"] = _digest(result)
    return result


def _validate(record: Mapping[str, Any], role: str) -> None:
    unsigned = {key: value for key, value in record.items() if key != "identity_sha256"}
    if record.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"{role} identity schema is unsupported")
    if record.get("identity_sha256") != _digest(unsigned):
        raise ValueError(f"{role} identity digest does not match its contents")


def _file(
    path: Path, logical_path: str | None = None, *, byte_limit: int = _MAX_FILE_BYTES
) -> dict[str, Any]:
    """Read one bounded regular file and retain missing or unsupported states."""
    lexical = Path(os.path.abspath(path))
    row: dict[str, Any] = {
        "path": str(lexical),
        "logical_path": logical_path,
        "resolved_path": None,
        "status": "missing",
        "bytes": None,
        "sha256": None,
        "symlink": lexical.is_symlink(),
    }
    try:
        resolved = lexical.resolve(strict=True)
        before = resolved.stat()
    except FileNotFoundError:
        return row
    except (OSError, RuntimeError) as exc:
        row.update(status="unreadable", error_type=type(exc).__name__)
        return row
    row["resolved_path"] = str(resolved)
    if not resolved.is_file():
        row["status"] = "not_regular_file"
        return row
    if before.st_size > _MAX_FILE_BYTES:
        row.update(status="oversize", bytes=before.st_size)
        return row
    if before.st_size > max(0, byte_limit):
        row.update(status="measurement_budget_exhausted", bytes=before.st_size)
        return row
    try:
        with resolved.open("rb") as stream:
            content = stream.read(_MAX_FILE_BYTES + 1)
        after = resolved.stat()
    except OSError as exc:
        row.update(status="unreadable", error_type=type(exc).__name__)
        return row
    if len(content) > _MAX_FILE_BYTES:
        row.update(status="oversize", bytes=after.st_size)
        return row
    if (
        before.st_dev != after.st_dev
        or before.st_ino != after.st_ino
        or before.st_size != after.st_size
        or before.st_mtime_ns != after.st_mtime_ns
        or len(content) != after.st_size
    ):
        row.update(status="changed_while_reading", bytes=after.st_size)
        return row
    row.update(status="read", bytes=len(content), sha256=_sha(content))
    return row


def _versions() -> dict[str, Any]:
    """Return a bounded, sorted view of installed distribution versions."""
    entries: list[dict[str, str]] = []
    unresolved: list[dict[str, str]] = []
    try:
        for index, dist in enumerate(metadata.distributions()):
            if index >= _MAX_DISTRIBUTIONS:
                unresolved.append(
                    {"status": "inventory_truncated", "limit": str(_MAX_DISTRIBUTIONS)}
                )
                break
            try:
                name, version = dist.metadata.get("Name"), dist.version
                location = str(Path(dist.locate_file("")).resolve(strict=False))
                if not isinstance(name, str) or not name.strip() or not version:
                    unresolved.append({"status": "missing_name_or_version"})
                    continue
                entries.append(
                    {"name": name.strip(), "version": str(version), "location": location}
                )
            except Exception as exc:  # Preserve a failing metadata entry as unknown.
                unresolved.append(
                    {"status": "unreadable_distribution", "error_type": type(exc).__name__}
                )
    except Exception as exc:  # Preserve a failing provider as unknown.
        unresolved.append({"status": "inventory_unavailable", "error_type": type(exc).__name__})
    entries.sort(key=lambda item: (item["name"].casefold(), item["version"], item["location"]))
    return {
        "status": "bound" if not unresolved else "incomplete",
        "entries": entries,
        "sha256": _digest({"entries": entries}),
        "unresolved": unresolved,
    }


def _runtime(pytest_version: str | None) -> dict[str, Any]:
    executable = Path(sys.executable).resolve(strict=False) if sys.executable else None
    return {
        "python_executable": str(executable) if executable else None,
        "python_version": sys.version,
        "implementation": sys.implementation.name,
        "implementation_version": platform.python_version(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "pytest_version": pytest_version,
        "distributions": _versions(),
    }


def _pytest_dist_version() -> str | None:
    try:
        return metadata.version("pytest")
    except metadata.PackageNotFoundError:
        return None


def _relative_paths(values: Sequence[str]) -> list[str]:
    if isinstance(values, (str, bytes)):
        raise ValueError("selected paths must be a sequence of relative paths")
    result: list[str] = []
    for value in values:
        if not isinstance(value, str) or not value or "\x00" in value:
            raise ValueError("selected paths must be non-empty strings")
        path = PurePosixPath(value.replace("\\", "/"))
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"selected path escapes the working directory: {value}")
        if path.as_posix() in ("", "."):
            raise ValueError("selected paths must name files or directories")
        result.append(path.as_posix())
    if len(result) > _MAX_PATHS:
        raise ValueError("selected path inventory exceeds the bounded identity limit")
    return result


def _candidate_dirs(cwd: Path, selected: Sequence[str]) -> set[Path]:
    result = {cwd}
    for value in selected:
        selected_path = cwd / value
        current = selected_path if selected_path.is_dir() else selected_path.parent
        while current == cwd or cwd in current.parents:
            result.add(current)
            if current == cwd:
                break
            current = current.parent
    return result


def _git(cwd: Path, paths: Sequence[str]) -> dict[str, Any]:
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    try:
        root_result = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            capture_output=True,
            timeout=5,
            env=env,
            check=False,
        )
        if root_result.returncode:
            return {
                "root": None,
                "head": None,
                "tree": None,
                "status": "not_established",
                "reason": "working_directory_is_not_a_git_checkout",
                "selected_status": {},
            }
        root = Path(os.fsdecode(root_result.stdout.strip())).resolve(strict=True)

        def git_value(*args: str) -> subprocess.CompletedProcess[bytes]:
            return subprocess.run(
                ["git", "--no-optional-locks", "-C", str(root), *args],
                capture_output=True,
                timeout=5,
                env=env,
                check=False,
            )

        head_result = git_value("rev-parse", "--verify", "HEAD")
        tree_result = git_value("rev-parse", "--verify", "HEAD^{tree}")
        if head_result.returncode or tree_result.returncode:
            head = tree = None
            revision = "not_established"
            reason = "git_checkout_has_no_resolved_head_and_tree"
        else:
            head = os.fsdecode(head_result.stdout.strip())
            tree = os.fsdecode(tree_result.stdout.strip())
            revision, reason = "bound", None
        repo_paths = set()
        for value in paths:
            candidate = Path(os.path.abspath(cwd / value))
            with suppress(ValueError):
                repo_paths.add(candidate.relative_to(root).as_posix())
        selected_status: dict[str, str] = {}
        status_ok, status_reason = True, None
        if repo_paths:
            proc = git_value(
                "--literal-pathspecs",
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                "--ignored=matching",
                "--",
                *sorted(repo_paths),
            )
            if proc.returncode:
                status_ok, status_reason = False, "git_status_failed"
            else:
                chunks = proc.stdout.split(b"\0")
                pos = 0
                while pos < len(chunks):
                    entry = chunks[pos]
                    pos += 1
                    if not entry:
                        continue
                    if len(entry) < 4:
                        status_ok, status_reason = False, "git_status_record_malformed"
                        continue
                    code, name = entry[:2].decode("ascii", "replace"), os.fsdecode(entry[3:])
                    if "?" in code:
                        value = "untracked"
                    elif "!" in code:
                        value = "ignored"
                    elif "U" in code:
                        value = "conflicted"
                    elif "D" in code:
                        value = "deleted"
                    elif "R" in code or "C" in code:
                        value = "renamed_or_copied"
                    else:
                        value = "modified"
                    selected_status[name] = value
                    if "R" in code or "C" in code:
                        if pos < len(chunks) and chunks[pos]:
                            selected_status[os.fsdecode(chunks[pos])] = value
                            pos += 1
                for value in repo_paths:
                    selected_status.setdefault(value, "clean")
        return {
            "root": str(root),
            "head": head,
            "tree": tree,
            "status": revision if status_ok else "incomplete",
            "reason": reason or status_reason,
            "selected_status": selected_status,
        }
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "root": None,
            "head": None,
            "tree": None,
            "status": "not_established",
            "reason": type(exc).__name__,
            "selected_status": {},
        }


def _blocking(
    records: Sequence[Mapping[str, Any]],
    surface: str,
    allowed: set[str] | frozenset[str] = frozenset(),
) -> list[dict[str, str]]:
    result = []
    for record in records:
        if record.get("status") == "read" or record.get("status") in allowed:
            continue
        result.append(
            {
                "surface": surface,
                "path": str(record.get("path") or ""),
                "status": str(record.get("status") or "unknown"),
                "reason": "required source bytes are not bound",
            }
        )
    return result


def parent_identity(
    *, cwd: Path, selected: Sequence[str], inputs: Sequence[Path]
) -> dict[str, Any]:
    """Bind selected source bytes, relevant harness files, inputs and Git state.

    Args:
        cwd: Working directory from which pytest is invoked.
        selected: Ordered cwd-relative pytest file or directory selections.
        inputs: Required data or manifest paths.

    Returns:
        JSON-safe identity with readiness states, blocking unknowns and a digest.
    """
    root = Path(cwd).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("pytest working directory must be a directory")
    selected_paths = _relative_paths(selected)
    if isinstance(inputs, (str, bytes)) or len(inputs) > _MAX_PATHS:
        raise ValueError("required input inventory exceeds the bounded path limit")
    input_paths = [Path(value) for value in inputs]
    directories = _candidate_dirs(root, selected_paths)
    candidate_count = (
        len(selected_paths)
        + len(input_paths)
        + len(directories) * (len(_CONFIG_NAMES) + 1 + len(_LOCK_NAMES))
    )
    if candidate_count > _MAX_PATHS:
        raise ValueError("candidate input inventory exceeds the bounded path limit")

    remaining_bytes = _MAX_TOTAL_BYTES
    cache: dict[str, dict[str, Any]] = {}

    def capture(path: Path, logical_path: str) -> dict[str, Any]:
        nonlocal remaining_bytes
        lexical = Path(os.path.abspath(path))
        key = str(lexical)
        saved = cache.get(key)
        if saved is None:
            saved = _file(lexical, logical_path, byte_limit=remaining_bytes)
            cache[key] = saved
            if saved["status"] == "read":
                remaining_bytes -= int(saved["bytes"])
        row = dict(saved)
        row["logical_path"] = logical_path
        return row

    selected_rows = [capture(root / value, value) for value in selected_paths]
    input_rows = [
        capture(path if path.is_absolute() else root / path, str(path)) for path in input_paths
    ]
    measured = []
    for directory in sorted(directories, key=lambda item: item.as_posix()):
        for name in (*_CONFIG_NAMES, _CONFTEXT_NAME, *_LOCK_NAMES):
            row = capture(directory / name, str(directory / name))
            if row["status"] == "missing":
                row["status"] = "candidate_absent"
            row["role"] = (
                "config_candidate"
                if name in _CONFIG_NAMES
                else "conftest"
                if name == _CONFTEXT_NAME
                else "lock_candidate"
            )
            measured.append(row)
    records = [*selected_rows, *input_rows, *measured]
    unique = {str(row["path"]) for row in records}
    if len(unique) > _MAX_PATHS:
        raise ValueError("measured file inventory exceeds the bounded path limit")
    total = _MAX_TOTAL_BYTES - remaining_bytes
    git_paths = [str(row["logical_path"]) for row in records if row.get("logical_path")]
    repository = _git(root, git_paths)
    runtime = _runtime(_pytest_dist_version())
    blocking = _blocking(selected_rows, "selected_source")
    blocking += _blocking(input_rows, "required_input")
    measured_surfaces = {
        "config_candidate": "pytest_config",
        "conftest": "conftest",
        "lock_candidate": "dependency_lock",
    }
    for row in measured:
        blocking += _blocking([row], measured_surfaces[row["role"]], {"candidate_absent"})
    budget_exhausted = any(row.get("status") == "measurement_budget_exhausted" for row in records)
    if budget_exhausted:
        blocking.append(
            {
                "surface": "measurement_budget",
                "path": "",
                "status": "exhausted",
                "reason": f"source reads reached the {_MAX_TOTAL_BYTES} byte bound",
            }
        )
    if repository["status"] != "bound":
        blocking.append(
            {
                "surface": "repository_revision",
                "path": str(repository.get("root") or ""),
                "status": str(repository["status"]),
                "reason": str(repository.get("reason") or "Git revision is not established"),
            }
        )
    if runtime["distributions"]["status"] != "bound":
        blocking += [
            {
                "surface": "runtime_versions",
                "path": "",
                "status": row["status"],
                "reason": "installed distribution inventory is incomplete",
            }
            for row in runtime["distributions"]["unresolved"]
        ]
    if runtime["pytest_version"] is None:
        blocking.append(
            {
                "surface": "pytest_version",
                "path": "",
                "status": "not_established",
                "reason": "pytest distribution version is unavailable in the parent",
            }
        )

    def git_state(row: Mapping[str, Any]) -> str:
        path, repo = row.get("path"), repository.get("root")
        if not isinstance(path, str) or not isinstance(repo, str):
            return "not_established"
        try:
            relative = Path(path).relative_to(repo).as_posix()
        except ValueError:
            return "outside_repository"
        return repository["selected_status"].get(relative, "not_selected")

    for row in selected_rows:
        row["git_status"] = git_state(row)
    for row in input_rows:
        row["git_status"] = git_state(row)
    return _seal(
        {
            "schema_version": SCHEMA_VERSION,
            "role": "parent",
            "cwd": str(root),
            "selected_paths": selected_paths,
            "input_paths": [str(path) for path in input_paths],
            "repository": repository,
            "selected": selected_rows,
            "inputs": input_rows,
            "measured_files": measured,
            "runtime": runtime,
            "measurement_limits": {
                "max_file_bytes": _MAX_FILE_BYTES,
                "max_total_bytes": _MAX_TOTAL_BYTES,
                "measured_bytes": total,
            },
            "readiness": {
                "selected_sources": "bound"
                if all(row["status"] == "read" for row in selected_rows)
                else "incomplete",
                "required_inputs": "bound"
                if all(row["status"] == "read" for row in input_rows)
                else "incomplete",
                "active_config": "candidate_set_bound"
                if all(
                    row["status"] in {"read", "candidate_absent"}
                    for row in measured
                    if row["role"] == "config_candidate"
                )
                else "incomplete",
                "conftest_sources": "bound"
                if all(
                    row["status"] in {"read", "candidate_absent"}
                    for row in measured
                    if row["role"] == "conftest"
                )
                else "incomplete",
                "dependency_locks": "bound"
                if all(
                    row["status"] in {"read", "candidate_absent"}
                    for row in measured
                    if row["role"] == "lock_candidate"
                )
                else "incomplete",
                "plugin_sources": "not_observed_in_parent",
                "runtime_versions": runtime["distributions"]["status"],
                "pytest_version": "bound" if runtime["pytest_version"] else "not_established",
                "repository_revision": repository["status"],
                "measurement_budget": "incomplete" if budget_exhausted else "bound",
            },
            "blocking_unknowns": blocking,
            "unresolved_by_construction": [
                {
                    "surface": "runtime_import_closure",
                    "status": "not_established",
                    "reason": "Parent inventory does not enumerate every transitive module imported by tests.",
                },
                {
                    "surface": "external_process_inputs",
                    "status": "not_established",
                    "reason": "Subprocesses and services need separate input receipts.",
                },
            ],
        }
    )


def _child_pytest_version(session: Any) -> str | None:
    module = sys.modules.get("pytest")
    version = getattr(module, "__version__", None)
    return version if isinstance(version, str) and version else _pytest_dist_version()


def _redact(argv: Sequence[Any]) -> tuple[list[str], list[str]]:
    result: list[str] = []
    redactions: list[str] = []
    redact_next = False
    for raw in argv:
        value = str(raw)
        if redact_next:
            result.append("<redacted>")
            redact_next = False
            continue
        option, equal, _ = value.partition("=")
        if any(secret in option.casefold() for secret in _SECRET_OPTIONS):
            redactions.append(option)
            result.append(option + "=<redacted>" if equal else option)
            redact_next = not equal
        else:
            result.append(value)
    return result, redactions


def child_identity(session: pytest.Session) -> dict[str, Any]:
    """Capture active pytest, interpreter, distribution and loaded plugin evidence."""
    config = session.config
    plugins: list[dict[str, Any]] = []
    for registered_name, plugin in config.pluginmanager.list_name_plugin():
        if plugin is None:
            continue
        module = plugin if isinstance(plugin, ModuleType) else inspect.getmodule(plugin)
        if module is None:
            module = sys.modules.get(type(plugin).__module__)
        module_name = getattr(module, "__name__", None) if module is not None else None
        source_name = getattr(module, "__file__", None) if module is not None else None
        if not isinstance(source_name, str) or not source_name:
            plugins.append(
                {
                    "registered_name": str(registered_name),
                    "module": module_name,
                    "source": None,
                    "status": "source_not_located",
                    "reason": "loaded plugin has no resolvable module source path",
                }
            )
            continue
        source = _file(Path(source_name), source_name)
        plugins.append(
            {
                "registered_name": str(registered_name),
                "module": module_name,
                "source": source,
                "status": "bound" if source["status"] == "read" else source["status"],
                "loader": type(getattr(module, "__loader__", None)).__name__,
            }
        )
    plugins.sort(
        key=lambda row: (
            str(row.get("registered_name") or ""),
            str(row.get("module") or ""),
            str((row.get("source") or {}).get("path") or ""),
        )
    )
    if config.inipath is None:
        active = {
            "status": "no_config",
            "file_status": "no_config",
            "path": None,
            "sha256": None,
        }
    else:
        active = _file(Path(config.inipath), str(config.inipath))
        active["file_status"] = active["status"]
        active["status"] = "bound" if active["file_status"] == "read" else active["status"]
    params = getattr(config, "invocation_params", None)
    argv, redactions = _redact(getattr(params, "args", ()) if params else ())
    runtime = _runtime(_child_pytest_version(session))
    blocking: list[dict[str, str]] = []
    if active["status"] not in {"bound", "no_config"}:
        blocking.append(
            {
                "surface": "active_config",
                "path": str(active.get("path") or ""),
                "status": active["status"],
                "reason": "pytest active config bytes are not bound",
            }
        )
    for plugin in plugins:
        if plugin["status"] != "bound":
            source = plugin.get("source") or {}
            blocking.append(
                {
                    "surface": "plugin_source",
                    "path": str(source.get("path") or ""),
                    "status": plugin["status"],
                    "reason": "loaded plugin source bytes are not bound",
                }
            )
    if runtime["distributions"]["status"] != "bound":
        blocking += [
            {
                "surface": "runtime_versions",
                "path": "",
                "status": row["status"],
                "reason": "installed distribution inventory is incomplete",
            }
            for row in runtime["distributions"]["unresolved"]
        ]
    if runtime["pytest_version"] is None:
        blocking.append(
            {
                "surface": "pytest_version",
                "path": "",
                "status": "not_established",
                "reason": "loaded pytest version is unavailable",
            }
        )
    return _seal(
        {
            "schema_version": SCHEMA_VERSION,
            "role": "child",
            "runtime": runtime,
            "pytest": {
                "rootpath": str(Path(config.rootpath).resolve(strict=False)),
                "active_config": active,
                "argv": argv,
                "argv_redactions": redactions,
                "argv_status": "redacted" if redactions else "observed",
            },
            "loaded_plugins": plugins,
            "readiness": {
                "active_config": "bound"
                if active["status"] in {"bound", "no_config"}
                else "incomplete",
                "plugin_sources": "bound"
                if all(item["status"] == "bound" for item in plugins)
                else "incomplete",
                "runtime_versions": runtime["distributions"]["status"],
                "pytest_version": "bound" if runtime["pytest_version"] else "not_established",
            },
            "blocking_unknowns": blocking,
            "unresolved_by_construction": [
                {
                    "surface": "compiled_plugin_code",
                    "status": "not_established",
                    "reason": "A file digest does not identify the executed code object.",
                },
                {
                    "surface": "transitive_import_closure",
                    "status": "not_established",
                    "reason": "Plugin sources and distribution versions do not enumerate all imports.",
                },
                {
                    "surface": "external_process_inputs",
                    "status": "not_established",
                    "reason": "Subprocesses and services need separate input receipts.",
                },
            ],
        }
    )


def _verify_file(snapshot: Mapping[str, Any], role: str) -> None:
    path = snapshot.get("path")
    if not isinstance(path, str) or not path:
        if snapshot.get("status") in {"candidate_absent", "no_config"}:
            return
        raise ValueError(f"{role} identity has no verifiable file path")
    actual = _file(Path(path), snapshot.get("logical_path"))
    expected_status = snapshot.get("file_status", snapshot.get("status"))
    if actual.get("status") != expected_status:
        raise ValueError(f"{role} file identity changed: {path}")
    for key in ("bytes", "sha256", "resolved_path", "symlink"):
        if actual.get(key) != snapshot.get(key):
            raise ValueError(f"{role} file identity changed: {path}")


def verify_identity(*, cwd: Path, parent: Mapping[str, Any], child: Mapping[str, Any]) -> None:
    """Re-read parent and child grounds and refuse stale measured inputs.

    Stable unreadable or unlocated inputs remain explicit. Callers use each
    identity's readiness and blocking_unknowns to decide whether to count it.

    Args:
        cwd: Working directory recorded by the parent identity.
        parent: Identity from parent_identity.
        child: Same-child identity from child_identity.

    Raises:
        ValueError: If a receipt is malformed or a measured input changed.
    """
    if not isinstance(parent, Mapping) or not isinstance(child, Mapping):
        raise ValueError("pytest identities must be mappings")
    _validate(parent, "parent")
    _validate(child, "child")
    if parent.get("role") != "parent" or child.get("role") != "child":
        raise ValueError("identity roles do not match parent and child contracts")
    root = Path(cwd).resolve(strict=True)
    if root != Path(str(parent.get("cwd"))).resolve(strict=True):
        raise ValueError("pytest attempt cwd differs from the parent identity")
    selected, input_paths = parent.get("selected_paths"), parent.get("input_paths")
    if not isinstance(selected, list) or not isinstance(input_paths, list):
        raise ValueError("parent identity lacks selected or required input paths")
    actual_parent = parent_identity(
        cwd=root, selected=selected, inputs=[Path(item) for item in input_paths]
    )
    if actual_parent["identity_sha256"] != parent["identity_sha256"]:
        raise ValueError("parent source, manifest, config, lock, runtime or Git identity changed")
    expected_runtime = child.get("runtime")
    if not isinstance(expected_runtime, Mapping):
        raise ValueError("child identity lacks interpreter and dependency versions")
    actual_runtime = _runtime(expected_runtime.get("pytest_version"))
    if expected_runtime.get("pytest_version") != _pytest_dist_version():
        raise ValueError("child pytest distribution version changed")
    if expected_runtime.get("python_executable") != actual_runtime.get("python_executable"):
        raise ValueError("child interpreter differs from the parent verifier environment")
    if _digest(expected_runtime) != _digest(actual_runtime):
        raise ValueError("child interpreter or installed dependency versions changed")
    pytest_context = child.get("pytest")
    if not isinstance(pytest_context, Mapping):
        raise ValueError("child identity lacks pytest configuration")
    active = pytest_context.get("active_config")
    if isinstance(active, Mapping):
        _verify_file(active, "pytest configuration")
    plugins = child.get("loaded_plugins")
    if not isinstance(plugins, list):
        raise ValueError("child identity lacks a loaded-plugin inventory")
    for plugin in plugins:
        if not isinstance(plugin, Mapping):
            raise ValueError("child plugin inventory contains a malformed entry")
        source = plugin.get("source")
        if isinstance(source, Mapping):
            _verify_file(source, "pytest plugin")
