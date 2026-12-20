"""Internal bound source reads and producer output provenance."""

from __future__ import annotations

import ast
import builtins
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import runpy
import sys
import threading
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from tools.lib.fs import FileReadMeasurement, measure_file_reads
from tools.quality.validation.depth_n_output_declaration import (
    DEPTH_N_GENERATED_FAMILY,
    DEPTH_N_WORKFLOW,
    read_depth_n_declared_output,
)
from tools.quality.validation.lifecycle_audit_constants import (
    ScanExclusions,  # noqa: TC001 - Preserve runtime annotation resolution.
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _artifact_has_gy_provenance,
    _is_committed_artifact_scope_path,
    _load_marker_scan_exclusions,
    _normalize_repo_relative_path,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _minimal_repo_relative_directories,
    _repo_file_lstat_identity,
    _repo_source_file_is_safe,
    _snapshot_regular_repo_file,
    _snapshot_selected_output_root_files,
)
from tools.quality.validation.lifecycle_registry_support import (
    _family_lifecycle_schema_prefixes,
    _validated_declared_output_paths,
)


class _ObservedSourceBinaryReader:
    """Hash bytes actually returned by one bounded candidate-file read."""

    def __init__(
        self,
        stream: BinaryIO,
        *,
        path: str,
        expected_sha256: str,
        expected_bytes: int,
        measurement: FileReadMeasurement,
    ) -> None:
        self._stream = stream
        self._path = path
        self._expected_sha256 = expected_sha256
        self._expected_bytes = expected_bytes
        self._measurement = measurement
        self._digest = hashlib.sha256()
        self._byte_count = 0
        self._read_called = False
        self._seek_called = False
        self._unsupported_access = False
        self._closed = False

    def _record(self, value: object) -> None:
        if isinstance(value, (bytes, bytearray, memoryview)):
            data = bytes(value)
            self._digest.update(data)
            self._byte_count += len(data)
            self._read_called = True

    def read(self, size: int = -1) -> bytes:
        value = self._stream.read(size)
        self._record(value)
        return value

    def read1(self, size: int = -1) -> bytes:
        reader = getattr(self._stream, "read1", self._stream.read)
        value = reader(size)
        self._record(value)
        return value

    def readall(self) -> bytes:
        reader = getattr(self._stream, "readall", self._stream.read)
        value = reader()
        self._record(value)
        return value

    def readinto(self, buffer: bytearray | memoryview) -> int | None:
        count = self._stream.readinto(buffer)
        if count:
            self._record(memoryview(buffer)[:count])
        return count

    def readinto1(self, buffer: bytearray | memoryview) -> int | None:
        reader = getattr(self._stream, "readinto1", self._stream.readinto)
        count = reader(buffer)
        if count:
            self._record(memoryview(buffer)[:count])
        return count

    def readline(self, size: int = -1) -> bytes:
        value = self._stream.readline(size)
        self._record(value)
        return value

    def readlines(self, hint: int = -1) -> list[bytes]:
        values = self._stream.readlines(hint)
        for value in values:
            self._record(value)
        return values

    def seek(self, offset: int, whence: int = 0) -> int:
        self._seek_called = True
        return self._stream.seek(offset, whence)

    def __iter__(self) -> _ObservedSourceBinaryReader:
        return self

    def __next__(self) -> bytes:
        value = self.readline()
        if not value:
            raise StopIteration
        return value

    def __enter__(self) -> _ObservedSourceBinaryReader:
        self._stream.__enter__()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        try:
            result = self._stream.__exit__(exc_type, exc, tb)
        finally:
            self.close()
        return bool(result)

    def close(self) -> None:
        if self._closed:
            return
        try:
            self._stream.close()
        finally:
            self._closed = True
            digest = self._digest.hexdigest()
            self._measurement.record(
                Path(self._path),
                "observed_python_binary_read",
                status="read" if self._read_called else "opened_without_read",
                bytes=self._byte_count,
                sha256=digest if self._read_called else None,
                complete_candidate_read=(
                    self._read_called
                    and not self._seek_called
                    and not self._unsupported_access
                    and self._byte_count == self._expected_bytes
                    and digest == self._expected_sha256
                ),
            )

    def __getattr__(self, name: str) -> object:
        if name in {"raw", "peek", "fileno", "detach"}:
            self._unsupported_access = True
        return getattr(self._stream, name)


_SOURCE_PATH_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_])((?:architecture|src|tools|tests)/"
    r"(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+)"
)


def _source_of_truth_path_candidates(value: object) -> tuple[str, ...]:
    """Parse exact path-shaped selectors; declarations alone never grant source role."""
    if not isinstance(value, str):
        return ()
    paths = {
        normalized
        for match in _SOURCE_PATH_TOKEN.finditer(value)
        if (normalized := _normalize_repo_relative_path(match.group(1).rstrip(".,;:")))
    }
    return tuple(sorted(paths))


def _sha256_regular_file(path: Path) -> str | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _environment_sha256() -> str:
    frozen = json.dumps(
        sorted(os.environ.items()),
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(frozen).hexdigest()


def _configured_check_module(
    family: dict[str, Any],
) -> tuple[str, tuple[str, ...]] | None:
    """Accept only the declared ``uv run python -m ... --check`` command shape."""
    command = family.get("check_command")
    workflow = family.get("workflow")
    if (
        not isinstance(command, list)
        or len(command) < 6
        or any(not isinstance(item, str) or not item for item in command)
        or command[:4] != ["uv", "run", "python", "-m"]
        or not isinstance(workflow, str)
        or not workflow.endswith(".py")
    ):
        return None
    module_name = command[4]
    expected_module = workflow[:-3].replace("/", ".")
    arguments = tuple(command[5:])
    if module_name != expected_module or "--check" not in arguments:
        return None
    if any(flag in arguments for flag in ("--write", "--declare", "--declare-proof-input")):
        return None
    return module_name, arguments


def _verified_source_input_read_paths(
    repo_root: Path,
    gy_families: list[dict[str, Any]],
    *,
    output_root_files: set[str],
    producer_outputs_by_family: dict[str, set[str]],
    family_output_paths: dict[int, list[str]],
    scope_exclusions: ScanExclusions,
) -> set[str]:
    """Subtract only exact source candidates read by a successful bound check run.

    Source declarations choose candidates inside that family's selected output roots.
    Same-process reads qualify only while the complete selected-root member set, byte
    identities, workflow, arguments, environment, and declared output identities stay
    stable. This proves bounded Python file-read use, not causality or authority.
    """
    qualified: set[str] = set()
    for family in gy_families:
        if family.get("lifecycle") != "generated_committed":
            continue
        family_id = str(family.get("id") or "")
        outputs = set(family_output_paths.get(id(family), [])) | set(
            producer_outputs_by_family.get(family_id, set())
        )
        output_root_directories = tuple(
            _minimal_repo_relative_directories(
                {
                    PurePosixPath(output).parent.as_posix()
                    for output in outputs
                    if PurePosixPath(output).parent.as_posix() != "."
                }
            )
        )
        if not output_root_directories:
            continue
        candidates = tuple(
            sorted(
                path
                for path in _source_of_truth_path_candidates(family.get("source_of_truth"))
                if path in output_root_files
                and any(path.startswith(f"{root}/") for root in output_root_directories)
            )
        )
        if not candidates:
            continue
        try:
            qualified.update(
                _execute_bound_family_check_for_source_reads(
                    repo_root,
                    family,
                    candidates=candidates,
                    outputs=tuple(sorted(outputs)),
                    output_root_directories=output_root_directories,
                    scope_exclusions=scope_exclusions,
                )
            )
        except (OSError, RuntimeError, ValueError, TypeError):
            # Unsupported or stale observations leave every candidate unaccounted.
            continue
    return qualified


def _execute_bound_family_check_for_source_reads(
    repo_root: Path,
    family: dict[str, Any],
    *,
    candidates: tuple[str, ...],
    outputs: tuple[str, ...],
    output_root_directories: tuple[str, ...],
    scope_exclusions: ScanExclusions,
) -> set[str]:
    """Run a supported check and recheck the selected output-root basis."""
    configured = _configured_check_module(family)
    if configured is None or not candidates or not outputs or not output_root_directories:
        return set()
    module_name, arguments = configured
    workflow = family.get("workflow")
    assert isinstance(workflow, str)
    workflow_relative = _normalize_repo_relative_path(workflow)
    workflow_path = repo_root / workflow_relative if workflow_relative else Path()
    workflow_digest_before = _sha256_regular_file(workflow_path)
    if workflow_digest_before is None or not _repo_source_file_is_safe(
        repo_root, workflow_relative
    ):
        return set()

    expected_module = workflow_relative[:-3].replace("/", ".")
    try:
        module_spec = importlib.util.find_spec(module_name)
    except (ImportError, ModuleNotFoundError, ValueError):
        return set()
    if (
        module_name != expected_module
        or module_spec is None
        or not isinstance(module_spec.origin, str)
        or not module_spec.origin.endswith(".py")
    ):
        return set()
    try:
        module_path = Path(module_spec.origin).resolve(strict=True)
    except OSError:
        return set()
    module_digest_before = _sha256_regular_file(module_path)
    if module_digest_before is None or module_digest_before != workflow_digest_before:
        return set()

    # ``uv run python`` must resolve to the same project environment as this process.
    active_prefix = Path(sys.prefix).resolve()
    code_root = next(
        (
            parent
            for parent in module_path.parents
            if (parent / ".venv").is_dir() and (parent / ".venv").resolve() == active_prefix
        ),
        None,
    )
    if code_root is None:
        return set()
    if threading.active_count() != 1:
        return set()
    active_environment = os.environ.get("VIRTUAL_ENV")
    if active_environment and Path(active_environment).resolve() != Path(sys.prefix).resolve():
        return set()

    check_cwd_value = family.get("check_cwd", ".")
    if not isinstance(check_cwd_value, str):
        return set()
    if check_cwd_value in {"", "."}:
        check_cwd = repo_root
    else:
        declared_cwd = Path(check_cwd_value)
        if declared_cwd.is_absolute():
            try:
                check_cwd = declared_cwd.resolve(strict=True)
                check_cwd.relative_to(code_root)
            except (OSError, ValueError):
                return set()
            if check_cwd != declared_cwd:
                return set()
        else:
            check_cwd_relative = _normalize_repo_relative_path(check_cwd_value)
            if not check_cwd_relative:
                return set()
            check_cwd = repo_root
            for part in PurePosixPath(check_cwd_relative).parts:
                check_cwd = check_cwd / part
                if check_cwd.is_symlink():
                    return set()
            try:
                check_cwd.resolve(strict=True).relative_to(code_root)
            except (OSError, ValueError):
                return set()
        if not check_cwd.is_dir() or check_cwd.is_symlink():
            return set()

    if "--world-cas" in arguments:
        index = arguments.index("--world-cas")
        if index + 1 >= len(arguments):
            return set()
        cas_path = Path(arguments[index + 1])
        if not cas_path.is_absolute():
            cas_path = check_cwd / cas_path
        if cas_path.is_symlink() or not cas_path.is_dir():
            # Some check entrypoints build a missing CAS as a convenience. Never do that here.
            return set()

    output_root_before = _snapshot_selected_output_root_files(
        repo_root,
        output_root_directories,
    )
    if output_root_before is None:
        return set()
    output_identities: set[tuple[int, int]] = set()
    for relative in outputs:
        identity = _repo_file_lstat_identity(repo_root, relative)
        if identity is None:
            return set()
        output_identities.add(identity)
    candidate_hashes: dict[str, tuple[tuple[int, int], str, int]] = {}
    for relative in candidates:
        identity = _repo_file_lstat_identity(repo_root, relative)
        if identity is None or identity in output_identities or relative in outputs:
            continue
        snapshot = _snapshot_regular_repo_file(repo_root, relative)
        if snapshot is None or (snapshot[0], snapshot[1]) != identity:
            continue
        candidate_hashes[relative] = (identity, snapshot[5], snapshot[2])
    if not candidate_hashes:
        return set()

    environment_digest = _environment_sha256()
    candidate_by_absolute_path = {
        (repo_root / relative).absolute(): (relative, sha, byte_count)
        for relative, (_identity, sha, byte_count) in candidate_hashes.items()
    }
    unsupported_candidates: set[str] = set()
    read_events: list[dict[str, Any]] = []
    old_builtin_open = builtins.open
    old_io_open = io.open
    old_argv = sys.argv
    old_path = list(sys.path)
    old_cwd = Path.cwd()
    old_dont_write_bytecode = sys.dont_write_bytecode
    old_environment = dict(os.environ)
    stdout = io.StringIO()
    stderr = io.StringIO()
    exit_code = 1
    environment_changed_during_invocation = False
    snapshot: dict[str, Any] = {"inputs": []}
    try:
        with measure_file_reads(repo_root) as measurement:

            def _observed_open_factory(original_open: Any) -> Any:
                def _observed_open(
                    file: object,
                    mode: str = "r",
                    *args: object,
                    **kwargs: object,
                ) -> Any:
                    stream = original_open(file, mode, *args, **kwargs)
                    if not isinstance(file, (str, bytes, os.PathLike)):
                        return stream
                    try:
                        raw_path = Path(os.fsdecode(file))
                    except (TypeError, ValueError):
                        return stream
                    absolute = raw_path if raw_path.is_absolute() else Path.cwd() / raw_path
                    try:
                        absolute = Path(os.path.abspath(absolute))
                    except OSError:
                        return stream
                    source = candidate_by_absolute_path.get(absolute)
                    if source is None or not ("r" in mode or "+" in mode):
                        return stream
                    relative, expected_sha, expected_bytes = source
                    if "b" not in mode:
                        unsupported_candidates.add(relative)
                        measurement.record(
                            Path(relative),
                            "observed_python_text_read_unsupported",
                            status="unsupported",
                        )
                        return stream
                    return _ObservedSourceBinaryReader(
                        stream,
                        path=relative,
                        expected_sha256=expected_sha,
                        expected_bytes=expected_bytes,
                        measurement=measurement,
                    )

                return _observed_open

            builtins.open = _observed_open_factory(old_builtin_open)
            io.open = _observed_open_factory(old_io_open)
            sys.dont_write_bytecode = True
            sys.path[:] = [str(code_root), str(code_root / "src"), *old_path]
            sys.argv = [str(module_path), *arguments]
            os.chdir(check_cwd)
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                try:
                    runpy.run_module(module_name, run_name="__main__", alter_sys=True)
                    exit_code = 0
                except SystemExit as exc:
                    exit_code = (
                        0 if exc.code is None else int(exc.code) if isinstance(exc.code, int) else 1
                    )
                except Exception:
                    exit_code = 1
            snapshot = measurement.snapshot(complete_verdict=False)
    except (OSError, RuntimeError, ValueError, TypeError):
        return set()
    finally:
        environment_changed_during_invocation = _environment_sha256() != environment_digest
        os.environ.clear()
        os.environ.update(old_environment)
        builtins.open = old_builtin_open
        io.open = old_io_open
        sys.argv = old_argv
        sys.path[:] = old_path
        sys.dont_write_bytecode = old_dont_write_bytecode
        os.chdir(old_cwd)

    if exit_code != 0 or environment_changed_during_invocation:
        return set()
    if (
        _sha256_regular_file(workflow_path) != workflow_digest_before
        or _sha256_regular_file(module_path) != module_digest_before
    ):
        return set()
    output_root_after = _snapshot_selected_output_root_files(
        repo_root,
        output_root_directories,
    )
    if output_root_after is None or output_root_after != output_root_before:
        return set()
    for relative, (expected_identity, expected_digest, expected_bytes) in candidate_hashes.items():
        candidate_snapshot = _snapshot_regular_repo_file(repo_root, relative)
        if candidate_snapshot is None:
            return set()
        if (
            (candidate_snapshot[0], candidate_snapshot[1]) != expected_identity
            or candidate_snapshot[5] != expected_digest
            or candidate_snapshot[2] != expected_bytes
        ):
            return set()

    for item in snapshot["inputs"]:
        if item.get("operation") == "observed_python_binary_read" and item.get("status") == "read":
            read_events.append(item)
    qualified: set[str] = set()
    for relative, (_identity, expected_digest, expected_bytes) in candidate_hashes.items():
        if relative in unsupported_candidates:
            continue
        if any(
            event.get("path") == relative
            and event.get("complete_candidate_read") is True
            and event.get("bytes") == expected_bytes
            and event.get("sha256") == expected_digest
            for event in read_events
        ):
            qualified.add(relative)
    return qualified


def _producer_declared_gy_outputs(
    repo_root: Path,
    gy_families: list[dict[str, Any]],
    issues: list[dict[str, Any]] | None = None,
    *,
    scope_exclusions: ScanExclusions | None = None,
    schema_versions_by_family: dict[str, dict[str, str]] | None = None,
) -> dict[str, set[str]]:
    if scope_exclusions is None:
        scope_exclusions = _load_marker_scan_exclusions(repo_root, issues)
    outputs_by_family: dict[str, set[str]] = {}
    for family in gy_families:
        if family.get("lifecycle") != "generated_committed":
            continue
        family_id = str(family.get("id") or "")
        workflow = str(family.get("workflow") or "")
        if not workflow:
            if issues is not None:
                issues.append(
                    {
                        "code": "layer3_gy_producer_workflow_missing",
                        "family_id": family_id,
                    }
                )
            continue
        workflow_path = repo_root / workflow
        if not workflow_path.is_file():
            if issues is not None:
                issues.append(
                    {
                        "code": "layer3_gy_producer_workflow_missing",
                        "family_id": family_id,
                        "workflow": workflow,
                    }
                )
            continue
        declared, schemas = _load_producer_declared_outputs(
            repo_root,
            workflow_path,
            family_id,
            workflow,
            issues,
            scope_exclusions=scope_exclusions,
        )
        outputs_by_family[family_id] = declared
        if schema_versions_by_family is not None:
            schema_versions_by_family[family_id] = schemas
    return outputs_by_family


def _load_producer_declared_outputs(
    repo_root: Path,
    workflow_path: Path,
    family_id: str,
    workflow: str,
    issues: list[dict[str, Any]] | None,
    *,
    scope_exclusions: ScanExclusions,
) -> tuple[set[str], dict[str, str]]:
    if family_id == DEPTH_N_GENERATED_FAMILY or workflow == DEPTH_N_WORKFLOW:
        issue_sink = issues if issues is not None else []
        try:
            if (family_id, workflow) != (DEPTH_N_GENERATED_FAMILY, DEPTH_N_WORKFLOW):
                raise ValueError("Depth-N registration does not name its canonical workflow")
            snapshot = _snapshot_regular_repo_file(repo_root, workflow)
            if snapshot is None:
                raise ValueError("Depth-N workflow source is unreadable or not a regular file")
            declaration_source = workflow_path.read_bytes()
            if (
                hashlib.sha256(declaration_source).hexdigest() != snapshot[5]
                or _snapshot_regular_repo_file(repo_root, workflow) != snapshot
            ):
                raise ValueError("Depth-N workflow source changed during declaration read")
            path = read_depth_n_declared_output(ast.parse(declaration_source, filename=workflow))
        except (OSError, SyntaxError, ValueError) as exc:
            issue_sink.append(
                {
                    "code": "layer3_gy_producer_declared_outputs_unloadable",
                    "family_id": family_id,
                    "workflow": workflow,
                    "detail": f"{type(exc).__name__}: {exc}",
                }
            )
            return set(), {}
        outputs = _validated_producer_output_paths(
            [path], family_id, workflow, issue_sink, scope_exclusions
        )
        return outputs, {}

    module_name = (
        "_policyos_gy_declared_outputs_"
        + hashlib.sha256(str(workflow_path).encode("utf-8")).hexdigest()
    )
    spec = importlib.util.spec_from_file_location(module_name, workflow_path)
    if spec is None or spec.loader is None:
        if issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_producer_declared_outputs_unloadable",
                    "family_id": family_id,
                    "workflow": workflow,
                }
            )
        return set(), {}
    module = importlib.util.module_from_spec(spec)
    inserted_paths = _ensure_repo_import_paths(repo_root)
    previous_module = sys.modules.get(module_name)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # pragma: no cover - exercised by malformed probe modules.
        if issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_producer_declared_outputs_unloadable",
                    "family_id": family_id,
                    "workflow": workflow,
                    "detail": f"{type(exc).__name__}: {exc}",
                }
            )
        return set(), {}
    finally:
        if previous_module is None:
            sys.modules.pop(module_name, None)
        else:
            sys.modules[module_name] = previous_module
        for path in reversed(inserted_paths):
            with contextlib.suppress(ValueError):
                sys.path.remove(path)

    declared_outputs = getattr(module, "declared_outputs", None)
    if not callable(declared_outputs):
        if issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_producer_declared_outputs_missing",
                    "family_id": family_id,
                    "workflow": workflow,
                }
            )
        return set(), {}
    try:
        raw_outputs = declared_outputs()
    except Exception as exc:  # pragma: no cover - exercised by malformed probe modules.
        if issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_producer_declared_outputs_failed",
                    "family_id": family_id,
                    "workflow": workflow,
                    "detail": f"{type(exc).__name__}: {exc}",
                }
            )
        return set(), {}
    issue_sink = issues if issues is not None else []
    outputs = _validated_producer_output_paths(
        raw_outputs, family_id, workflow, issue_sink, scope_exclusions
    )
    schemas = _validated_declared_output_schemas(module, outputs, family_id, workflow, issue_sink)
    return outputs, schemas


def _validated_producer_output_paths(
    raw_outputs: object,
    family_id: str,
    workflow: str,
    issue_sink: list[dict[str, Any]],
    scope_exclusions: ScanExclusions,
) -> set[str]:
    declared_paths = _validated_declared_output_paths(
        raw_outputs,
        issue_sink,
        source="workflow.declared_outputs",
        present=True,
        family_id=family_id,
        workflow=workflow,
        bad_collection_code="layer3_gy_producer_declared_outputs_bad_type",
        bad_path_code="layer3_gy_producer_declared_output_bad_path",
        bad_item_type_code="layer3_gy_producer_declared_output_bad_type",
    )
    outputs: set[str] = set()
    for output in declared_paths:
        if not _is_committed_artifact_scope_path(
            output,
            scope_exclusions=scope_exclusions,
        ):
            issue_sink.append(
                {
                    "code": "layer3_gy_producer_declared_output_bad_path",
                    "family_id": family_id,
                    "workflow": workflow,
                    "path": output,
                }
            )
            continue
        outputs.add(output)
    return outputs


def _validated_declared_output_schemas(
    module: object,
    outputs: set[str],
    family_id: str,
    workflow: str,
    issues: list[dict[str, Any]],
) -> dict[str, str]:
    undeclared = object()
    declare = getattr(module, "declared_output_schema_versions", undeclared)
    if declare is undeclared:
        return {}
    try:
        schemas = declare()
    except Exception as exc:
        reason = type(exc).__name__
    else:
        if (
            isinstance(schemas, dict)
            and set(schemas) == outputs
            and all(
                PurePosixPath(output).suffix.lower() == ".json"
                and isinstance(version, str)
                and bool(version)
                and version == version.strip()
                for output, version in schemas.items()
            )
        ):
            return schemas
        reason = "expected_exact_schema_for_each_declared_json_output"
    issues.append(
        {
            "code": "layer3_gy_producer_output_schemas_invalid",
            "family_id": family_id,
            "workflow": workflow,
            "reason": reason,
        }
    )
    return {}


def _ensure_repo_import_paths(repo_root: Path) -> list[str]:
    inserted: list[str] = []
    for path in (repo_root, repo_root / "src"):
        value = str(path)
        if value not in sys.path:
            sys.path.insert(0, value)
            inserted.append(value)
    return inserted


def _validate_producer_output_provenance(
    repo_root: Path,
    family: dict[str, Any],
    output: str,
    issues: list[dict[str, Any]],
    *,
    expected_schema_version: str | None = None,
) -> None:
    family_id = str(family.get("id") or "")
    path = repo_root / output
    if not path.exists():
        return
    issue = {
        "code": "layer3_gy_producer_output_provenance_missing",
        "family_id": family_id,
        "path": output,
    }
    if expected_schema_version is None:
        if not _artifact_has_gy_provenance(
            path, schema_prefixes=_family_lifecycle_schema_prefixes(family)
        ):
            issues.append(issue)
        return

    observed_schema_version = None
    try:
        raw_output = path.read_bytes()
        issue["artifact_sha256"] = hashlib.sha256(raw_output).hexdigest()
        payload = json.loads(raw_output.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        reason = "json_output_unreadable"
    else:
        schema_version = payload.get("schema_version") if isinstance(payload, dict) else None
        if isinstance(schema_version, str):
            observed_schema_version = schema_version
        if observed_schema_version == expected_schema_version:
            return
        reason = (
            "top_level_schema_version_missing"
            if observed_schema_version is None
            else "schema_version_mismatch"
        )
    issues.append(
        {
            **issue,
            "reason": reason,
            "expected_schema_version": expected_schema_version,
            "observed_schema_version": observed_schema_version,
        }
    )


def _validate_source_integrity(
    repo_root: Path,
    family: dict[str, Any],
    outputs: list[str],
    issues: list[dict[str, Any]],
) -> None:
    family_id = str(family.get("id") or "")
    integrity = family.get("source_integrity_sha256")
    if not isinstance(integrity, dict):
        return
    for output in outputs:
        expected = str(integrity.get(output) or "")
        if not expected:
            issues.append(
                {
                    "code": "layer3_gy_source_integrity_digest_missing",
                    "family_id": family_id,
                    "path": output,
                }
            )
            continue
        path = repo_root / output
        if not path.is_file():
            issues.append(
                {
                    "code": "layer3_gy_source_output_missing",
                    "family_id": family_id,
                    "path": output,
                }
            )
            continue
        actual = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != expected:
            issues.append(
                {
                    "code": "layer3_gy_source_output_integrity_drift",
                    "family_id": family_id,
                    "path": output,
                    "expected": expected,
                    "actual": actual,
                }
            )
