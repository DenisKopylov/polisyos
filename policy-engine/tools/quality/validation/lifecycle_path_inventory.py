"""Internal safe repository path and output-root inventory."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import tomllib
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

from tools.quality.validation.directory_health_inventory import iter_git_paths, iter_nul_records
from tools.quality.validation.lifecycle_audit_constants import (
    GY_MARKER_CANDIDATE_EXTENSIONS,
    ScanExclusions,
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _artifact_has_gy_provenance,
    _is_committed_artifact_scope_path,
    _is_discovered_artifact_scope_path,
    _normalize_discovered_repo_relative_path,
    _normalize_repo_relative_path,
)
from tools.quality.validation.lifecycle_registry_support import _is_gy_lifecycle_family


def _minimal_repo_relative_directories(directories: Iterable[str]) -> list[str]:
    """Collapse overlapping repo-relative roots to their ancestor set."""
    normalized = {
        path for directory in directories if (path := _normalize_repo_relative_path(str(directory)))
    }
    minimal: list[str] = []
    for path in sorted(normalized, key=lambda value: (len(PurePosixPath(value).parts), value)):
        if any(path.startswith(f"{parent}/") for parent in minimal):
            continue
        minimal.append(path)
    return minimal


def _safe_repo_directory(repo_root: Path, relative: str) -> Path | None:
    """Resolve an existing repo directory without crossing a symlink."""
    repo_root = repo_root.resolve()
    normalized = _normalize_repo_relative_path(relative)
    if not normalized:
        return None
    path = repo_root
    for part in PurePosixPath(normalized).parts:
        path = path / part
        if path.is_symlink():
            return None
    try:
        path.resolve(strict=True).relative_to(repo_root)
    except (OSError, RuntimeError, ValueError):
        return None
    return path if path.is_dir() else None


def _repo_path_lstat(
    repo_root: Path,
    relative: str,
) -> tuple[Path, os.stat_result] | None:
    """Return one repo path's lstat after rejecting every symlink parent."""
    normalized = _normalize_discovered_repo_relative_path(relative)
    if not normalized:
        return None
    root = repo_root.resolve()
    path = root
    parts = PurePosixPath(normalized).parts
    for part in parts[:-1]:
        path = path / part
        try:
            parent_info = path.lstat()
        except OSError:
            return None
        if not stat.S_ISDIR(parent_info.st_mode):
            return None
    path = path / parts[-1]
    try:
        return path, path.lstat()
    except OSError:
        return None


def _repo_file_lstat_identity(repo_root: Path, relative: str) -> tuple[int, int] | None:
    """Return identity only for a regular leaf with nonsymlink parents."""
    observed = _repo_path_lstat(repo_root, relative)
    if observed is None:
        return None
    _path, info = observed
    if not stat.S_ISREG(info.st_mode):
        return None
    return info.st_dev, info.st_ino


def _snapshot_regular_repo_file(
    repo_root: Path,
    relative: str,
) -> tuple[int, int, int, int, int, str] | None:
    """Hash a regular nonsymlink file while binding its lstat identity and times."""
    observed = _repo_path_lstat(repo_root, relative)
    if observed is None:
        return None
    path, before = observed
    if not stat.S_ISREG(before.st_mode):
        return None
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        return None
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | nofollow | getattr(os, "O_CLOEXEC", 0),
        )
    except OSError:
        return None
    digest = hashlib.sha256()
    byte_count = 0
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (
            before.st_dev,
            before.st_ino,
        ):
            return None
        while chunk := os.read(descriptor, 1024 * 1024):
            digest.update(chunk)
            byte_count += len(chunk)
        after_descriptor = os.fstat(descriptor)
        after_path = path.lstat()
        if (
            (after_descriptor.st_dev, after_descriptor.st_ino) != (opened.st_dev, opened.st_ino)
            or (after_path.st_dev, after_path.st_ino) != (opened.st_dev, opened.st_ino)
            or after_descriptor.st_size != opened.st_size
            or after_descriptor.st_mtime_ns != opened.st_mtime_ns
            or after_descriptor.st_ctime_ns != opened.st_ctime_ns
            or byte_count != opened.st_size
        ):
            return None
    except OSError:
        return None
    finally:
        os.close(descriptor)
    return (
        opened.st_dev,
        opened.st_ino,
        byte_count,
        opened.st_mtime_ns,
        opened.st_ctime_ns,
        digest.hexdigest(),
    )


def _selected_output_root_member_inventory(
    repo_root: Path,
    output_root_directories: Iterable[str],
) -> tuple[list[str], list[str]]:
    """Enumerate all selected-root members and paths whose contents are unobservable.

    Membership is independent of marker suffixes and marker-scan exclusions. Directory
    symlinks are retained as leaf members but never traversed. Errors are returned for a
    typed fail-closed issue or source-read refusal rather than being treated as absence.
    """
    repo_root = repo_root.resolve()
    roots = tuple(_minimal_repo_relative_directories(output_root_directories))
    committed_paths, git_incomplete = _committed_output_root_member_paths(repo_root, roots)
    paths: set[str] = set(committed_paths)
    incomplete: set[str] = set(git_incomplete)

    def repo_relative(path: Path, fallback: str) -> str:
        try:
            return path.relative_to(repo_root).as_posix()
        except ValueError:
            return fallback

    for relative_directory in roots:
        root = _safe_repo_directory(repo_root, relative_directory)
        if root is None:
            if _repo_directory_resolution_is_unsafe(repo_root, relative_directory):
                incomplete.add(relative_directory)
            continue

        def record_walk_error(
            error: OSError,
            *,
            selected_root: Path = root,
            root_name: str = relative_directory,
        ) -> None:
            raw_path = error.filename
            error_path = Path(os.fsdecode(raw_path)) if raw_path else selected_root
            incomplete.add(repo_relative(error_path, root_name))

        for directory, dirnames, filenames in os.walk(
            root,
            topdown=True,
            onerror=record_walk_error,
            followlinks=False,
        ):
            current = Path(directory)
            for name in tuple(dirnames):
                path = current / name
                relative = repo_relative(path, relative_directory)
                try:
                    info = path.lstat()
                except OSError:
                    paths.add(relative)
                    incomplete.add(relative)
                    dirnames.remove(name)
                    continue
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                    paths.add(relative)
                    dirnames.remove(name)
            for name in filenames:
                path = current / name
                relative = repo_relative(path, relative_directory)
                paths.add(relative)
                try:
                    path.lstat()
                except OSError:
                    incomplete.add(relative)

    return sorted(paths), sorted(incomplete)


def _committed_output_root_member_paths(
    repo_root: Path,
    roots: tuple[str, ...],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Read committed members only below selected roots for this immutable HEAD."""
    if not roots:
        return (), ()
    try:
        head_result = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", "HEAD"],
            cwd=repo_root,
            check=False,
            capture_output=True,
        )
    except OSError:
        return (), roots
    if head_result.returncode == 1:
        # An initialized repository with no commit has no committed root members.
        return (), ()
    if head_result.returncode != 0:
        return (), roots
    head = head_result.stdout.decode("ascii", errors="strict").strip()
    try:
        prefix = _git_worktree_prefix(repo_root)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return (), roots
    return _committed_output_root_members_for_head(str(repo_root), head, prefix, roots)


@lru_cache(maxsize=128)
def _committed_output_root_members_for_head(
    repo_root: str,
    head: str,
    prefix: str,
    roots: tuple[str, ...],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Cache only immutable tree paths; every call still re-walks the working roots."""
    pathspec_prefix = f"{prefix}/" if prefix else ""
    pathspecs = [f":(top,literal){pathspec_prefix}{root}" for root in roots]
    command = ["git", "ls-tree", "-r", "--full-tree", "-z", head, "--", *pathspecs]
    try:
        process = subprocess.Popen(  # noqa: S603
            command,
            cwd=repo_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
    except OSError:
        return (), roots
    assert process.stdout is not None
    paths: set[str] = set()
    malformed = False
    try:
        chunks = iter(lambda: process.stdout.read(64 * 1024), b"")
        for record in iter_nul_records(chunks):
            _metadata, separator, git_path = record.partition("\t")
            if not separator:
                malformed = True
                continue
            relative = git_path
            if prefix:
                prefix_with_separator = f"{prefix}/"
                if not relative.startswith(prefix_with_separator):
                    continue
                relative = relative[len(prefix_with_separator) :]
            normalized = _normalize_discovered_repo_relative_path(relative)
            if not normalized:
                malformed = True
                continue
            if any(normalized == root or normalized.startswith(f"{root}/") for root in roots):
                paths.add(normalized)
        returncode = process.wait()
        if returncode or malformed:
            return tuple(sorted(paths)), roots
        return tuple(sorted(paths)), ()
    finally:
        process.stdout.close()
        if process.poll() is None:
            process.terminate()
            process.wait()


def _repo_directory_resolution_is_unsafe(repo_root: Path, relative: str) -> bool:
    """Distinguish a missing output root from an existing unsafe or unreadable one."""
    path = repo_root.resolve()
    for part in PurePosixPath(relative).parts:
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if not stat.S_ISDIR(info.st_mode):
            return True
    return False


def _snapshot_output_root_member(repo_root: Path, relative: str) -> tuple[Any, ...] | None:
    """Bind one selected root member's identity and, when regular, its bytes."""
    observed = _repo_path_lstat(repo_root, relative)
    if observed is None:
        return None
    path, info = observed
    common = (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )
    if stat.S_ISREG(info.st_mode):
        snapshot = _snapshot_regular_repo_file(repo_root, relative)
        return ("regular", *snapshot) if snapshot is not None else None
    if stat.S_ISLNK(info.st_mode):
        try:
            return ("symlink", *common, os.readlink(path))
        except OSError:
            return None
    return ("other", *common)


def _snapshot_selected_output_root_files(
    repo_root: Path,
    output_root_directories: Iterable[str],
) -> dict[str, tuple[Any, ...]] | None:
    """Recompute complete root membership and bind each member before and after checks."""
    paths, incomplete = _selected_output_root_member_inventory(
        repo_root,
        output_root_directories,
    )
    if incomplete:
        return None
    snapshot: dict[str, tuple[Any, ...]] = {}
    for relative in paths:
        member = _snapshot_output_root_member(repo_root, relative)
        if member is None:
            return None
        snapshot[relative] = member
    return snapshot


def _repo_file_is_safe(repo_root: Path, relative: str) -> bool:
    """Require a repo-contained regular file with nonsymlink parent traversal.

    The leaf may be a file symlink when its resolved target is a regular file inside the
    repository. This is the existing inventory policy; source-read eligibility is stricter.
    """
    normalized = _normalize_discovered_repo_relative_path(relative)
    if not normalized:
        return False
    root = repo_root.resolve()
    path = root
    parts = PurePosixPath(normalized).parts
    for part in parts[:-1]:
        path = path / part
        if path.is_symlink():
            return False
    path = root.joinpath(*parts)
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return False
    return resolved.is_file()


def _repo_source_file_is_safe(repo_root: Path, relative: str) -> bool:
    """Require a regular nonsymlink leaf and nonsymlink parents for read witnesses."""
    return _repo_file_lstat_identity(repo_root, relative) is not None


def _iter_repo_relative_output_files(
    repo_root: Path,
    directories: Iterable[str],
    *,
    issues: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Return every member under explicit roots, not only marker-readable formats."""
    paths, incomplete = _selected_output_root_member_inventory(repo_root, directories)
    if issues is not None:
        issues.extend(
            {
                "code": "layer3_gy_output_root_inventory_incomplete",
                "path": relative,
            }
            for relative in incomplete
        )
    return paths


def _iter_gy_marked_artifact_files(
    repo_root: Path,
    scope_exclusions: ScanExclusions,
    *,
    extra_candidate_paths: Iterable[str] = (),
) -> list[str]:
    repo_root = repo_root.resolve()
    paths: set[str] = set()
    for path in _iter_repo_artifact_candidate_files(
        repo_root,
        scope_exclusions,
        extra_candidate_paths=extra_candidate_paths,
    ):
        if _artifact_has_gy_provenance(path):
            paths.add(path.relative_to(repo_root).as_posix())
    return sorted(paths)


def _iter_repo_artifact_candidate_files(
    repo_root: Path,
    scope_exclusions: ScanExclusions,
    *,
    extra_candidate_paths: Iterable[str] = (),
) -> list[Path]:
    """Inventory tracked and fresh nonignored files without walking the worktree."""
    repo_root = repo_root.resolve()
    prefix = _git_worktree_prefix(repo_root)
    paths: set[Path] = set()
    path_sources = (
        ("ls-files", "--cached", "--full-name"),
        ("ls-files", "--others", "--exclude-standard", "--full-name"),
    )
    for command_args in path_sources:
        for git_path in iter_git_paths(repo_root, *command_args):
            if prefix:
                prefix_with_separator = f"{prefix}/"
                if not git_path.startswith(prefix_with_separator):
                    continue
                relative = git_path[len(prefix_with_separator) :]
            else:
                relative = git_path
            normalized = _normalize_discovered_repo_relative_path(relative)
            if (
                not normalized
                or Path(normalized).suffix.lower() not in GY_MARKER_CANDIDATE_EXTENSIONS
            ):
                continue
            if not _is_discovered_artifact_scope_path(
                normalized,
                scope_exclusions=scope_exclusions,
            ):
                continue
            if _repo_file_is_safe(repo_root, normalized):
                paths.add(repo_root / normalized)
    for relative in extra_candidate_paths:
        normalized = _normalize_discovered_repo_relative_path(relative)
        if (
            normalized
            and Path(normalized).suffix.lower() in GY_MARKER_CANDIDATE_EXTENSIONS
            and _is_discovered_artifact_scope_path(
                normalized,
                scope_exclusions=scope_exclusions,
            )
            and _repo_file_is_safe(repo_root, normalized)
        ):
            paths.add(repo_root / normalized)
    return sorted(paths)


def _git_worktree_prefix(repo_root: Path) -> str:
    """Return the current directory's prefix relative to its Git worktree."""
    result = subprocess.run(
        ["git", "rev-parse", "--show-prefix"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    prefix_bytes = result.stdout
    if prefix_bytes.endswith(b"\n"):
        prefix_bytes = prefix_bytes[:-1]
    prefix = prefix_bytes.decode("utf-8", errors="surrogateescape")
    return prefix.removesuffix("/")


def _owned_non_gy_allowlist(
    repo_root: Path,
    *,
    gy_paths: set[str],
    issues: list[dict[str, Any]] | None = None,
    scope_exclusions: ScanExclusions,
    additional_paths: Iterable[str] = (),
) -> set[str]:
    allowed: set[str] = set(additional_paths)
    allowed.update(
        _policy_design_case_inventory_non_gy_paths(
            repo_root,
            gy_paths=gy_paths,
            scope_exclusions=scope_exclusions,
        )
    )
    allowed.update(_generated_artifact_non_gy_outputs(repo_root, gy_paths=gy_paths))
    allowed.update(
        _generated_artifact_gy_output_root_allowlist(
            repo_root,
            gy_paths=gy_paths,
            issues=issues,
            scope_exclusions=scope_exclusions,
        )
    )
    allowed.update(_public_surface_contract_non_gy_paths(repo_root, gy_paths=gy_paths))
    return allowed


def _untracked_finder_ds_store_output_root_paths(
    repo_root: Path,
    output_root_files: set[str],
    *,
    gy_paths: set[str],
) -> set[str]:
    """Classify only untracked Finder metadata inside selected output roots."""
    candidates = {
        path
        for path in output_root_files
        if PurePosixPath(path).name == ".DS_Store" and path not in gy_paths
    }
    if not candidates:
        return set()

    try:
        prefix = _git_worktree_prefix(repo_root)
        prefix_with_separator = f"{prefix}/" if prefix else ""
        tracked: set[str] = set()
        for git_path in iter_git_paths(repo_root, "ls-files", "--cached", "--full-name"):
            if prefix:
                if not git_path.startswith(prefix_with_separator):
                    continue
                relative = git_path[len(prefix_with_separator) :]
            else:
                relative = git_path
            if relative in candidates:
                tracked.add(relative)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return set()

    return {
        path
        for path in candidates - tracked
        if _is_finder_ds_store_file(repo_root, path)
        and not _artifact_has_gy_provenance(repo_root / path)
    }


def _finder_single_leaf_metadata(data: bytes) -> bool:
    """Recognize the bounded three-block Finder layout, failing closed on other layouts."""
    import struct

    if len(data) < 4 + 2048:
        return False
    version, magic, offset, size, repeated = struct.unpack_from(">I4sIII", data)
    if (
        (version, magic, size) != (1, b"Bud1", 2048)
        or offset != repeated
        or offset % size
        or offset + size + 4 != len(data)
    ):
        return False
    root = offset + 4
    count, reserved, allocator, database, leaf = struct.unpack_from(">5I", data, root)
    if (count, reserved, allocator, database) != (3, 0, offset | 11, 64 | 5):
        return False
    # The padded 256-entry block map is followed by one named DSDB record.
    if any(data[root + 20 : root + 1032]) or struct.unpack_from(">I5sI", data, root + 1032) != (
        1,
        b"\x04DSDB",
        1,
    ):
        return False
    leaf_offset, leaf_size = leaf & ~31, 1 << (leaf & 31)
    if (
        leaf_size < 32
        or leaf_offset < 96
        or leaf_offset % leaf_size
        or leaf_offset + leaf_size > offset
    ):
        return False
    node, levels, records, nodes, page = struct.unpack_from(">5I", data, 68)
    if (node, levels, nodes, page) != (2, 0, 1, 4096) or records > (leaf_size - 8) // 12:
        return False
    start = leaf_offset + 4
    if struct.unpack_from(">2I", data, start) != (0, records):
        return False
    return _finder_directory_records(data[start + 8 : start + leaf_size], records)


def _finder_directory_records(body: bytes, count: int) -> bool:
    """Accept only the observed size/time records and zero-filled leaf padding.

    This is a deliberately narrow Finder directory-cache profile. It does
    not interpret other Finder record types or unused allocator pages.
    """
    tags = (b"lg1Scomp", b"moDDblob", b"modDblob", b"ph1Scomp")
    if count % len(tags):
        return False
    position = 0
    names: set[str] = set()
    for _ in range(count // len(tags)):
        directory = None
        for tag in tags:
            units = int.from_bytes(body[position : position + 4], "big")
            position += 4
            if not 0 < units <= 255 or position + 2 * units + 16 > len(body):
                return False
            try:
                name = body[position : position + 2 * units].decode("utf-16-be")
            except UnicodeDecodeError:
                return False
            if directory is None:
                if name in names or name in {".", ".."} or "/" in name or not name.isprintable():
                    return False
                directory = name
                names.add(name)
            if name != directory:
                return False
            position += 2 * units
            if body[position : position + 8] != tag:
                return False
            position += 8
            if tag.endswith(b"blob"):
                if body[position : position + 4] != b"\x00\x00\x00\x08":
                    return False
                position += 4
            position += 8
            if position > len(body):
                return False
    return not any(body[position:])


def _is_finder_ds_store_file(repo_root: Path, relative: str) -> bool:
    """Validate a bounded Finder layout through a stable regular-file read."""
    observed = _repo_path_lstat(repo_root, relative)
    if observed is None:
        return False
    path, before = observed
    if (
        not stat.S_ISREG(before.st_mode)
        or not 2052 <= before.st_size <= 65540
        or before.st_nlink != 1
    ):
        return False
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        return False
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | nofollow | getattr(os, "O_CLOEXEC", 0),
        )
    except OSError:
        return False
    try:
        opened = os.fstat(descriptor)
        identity = (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        )
        opened_identity = (
            opened.st_dev,
            opened.st_ino,
            opened.st_size,
            opened.st_mtime_ns,
            opened.st_ctime_ns,
        )
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or opened_identity != identity:
            return False
        data = os.read(descriptor, opened.st_size + 1)
        after = os.fstat(descriptor)
        after_identity = (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        )
        try:
            after_path = path.lstat()
        except OSError:
            return False
        after_path_identity = (
            after_path.st_dev,
            after_path.st_ino,
            after_path.st_size,
            after_path.st_mtime_ns,
            after_path.st_ctime_ns,
        )
        return (
            len(data) == opened.st_size
            and _finder_single_leaf_metadata(data)
            and after_identity == identity
            and after_path_identity == identity
        )
    except OSError:
        return False
    finally:
        os.close(descriptor)


def _policy_design_case_inventory_non_gy_paths(
    repo_root: Path,
    *,
    gy_paths: set[str],
    scope_exclusions: ScanExclusions,
) -> set[str]:
    inventory_path = repo_root / "architecture/policy_design_case/inventory.json"
    if not inventory_path.is_file():
        return set()
    try:
        inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return set()
    allowed: set[str] = set()
    for path in _collect_policy_design_case_paths(inventory):
        if not path or path in gy_paths:
            continue
        if _is_committed_artifact_scope_path(
            path,
            scope_exclusions=scope_exclusions,
        ) and not _artifact_has_gy_provenance(repo_root / path):
            allowed.add(path)
    return allowed


def _collect_policy_design_case_paths(value: object) -> set[str]:
    paths: set[str] = set()
    if isinstance(value, str):
        if value.startswith("architecture/policy_design_case/"):
            paths.add(value)
        return paths
    if isinstance(value, dict):
        for item in value.values():
            paths.update(_collect_policy_design_case_paths(item))
        return paths
    if isinstance(value, list):
        for item in value:
            paths.update(_collect_policy_design_case_paths(item))
    return paths


def _generated_artifact_non_gy_outputs(repo_root: Path, *, gy_paths: set[str]) -> set[str]:
    generated_path = repo_root / "architecture/generated_artifacts.toml"
    if not generated_path.is_file():
        return set()
    try:
        generated = tomllib.loads(generated_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return set()
    allowed: set[str] = set()
    for family in generated.get("family", []):
        if not isinstance(family, dict) or _is_gy_lifecycle_family(family):
            continue
        for output in family.get("outputs") or []:
            path = str(output)
            if path and path not in gy_paths:
                allowed.add(path)
    return allowed


def _generated_artifact_gy_output_root_allowlist(
    repo_root: Path,
    *,
    gy_paths: set[str],
    issues: list[dict[str, Any]] | None,
    scope_exclusions: ScanExclusions,
) -> set[str]:
    generated_path = repo_root / "architecture/generated_artifacts.toml"
    if not generated_path.is_file():
        return set()
    try:
        generated = tomllib.loads(generated_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return set()
    allowed: set[str] = set()
    allowed_directories: set[str] = set()
    for entry in generated.get("gy_output_root_allowlist", []):
        if not isinstance(entry, dict):
            continue
        entry_id = str(entry.get("id") or "")
        for field in ("id", "owner", "rationale"):
            if not str(entry.get(field) or "").strip() and issues is not None:
                issues.append(
                    {
                        "code": "layer3_gy_output_root_allowlist_metadata_missing",
                        "entry_id": entry_id,
                        "field": field,
                    }
                )
        paths = {str(path) for path in entry.get("paths") or []}
        directories = {str(directory) for directory in entry.get("directories") or []}
        if not paths and not directories and issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_output_root_allowlist_empty",
                    "entry_id": entry_id,
                }
            )
        for path in sorted(paths):
            if _allowlisted_non_gy_path(
                repo_root,
                path,
                gy_paths=gy_paths,
                issues=issues,
                scope_exclusions=scope_exclusions,
            ):
                allowed.add(path)
        for directory in sorted(directories):
            normalized = _normalize_repo_relative_path(directory)
            if not normalized or _safe_repo_directory(repo_root, normalized) is None:
                if issues is not None:
                    issues.append(
                        {
                            "code": "layer3_gy_output_root_allowlist_directory_missing",
                            "entry_id": entry_id,
                            "path": directory,
                        }
                    )
                continue
            allowed_directories.add(normalized)
    for relative in _iter_repo_relative_output_files(
        repo_root,
        allowed_directories,
        issues=issues,
    ):
        if _allowlisted_non_gy_path(
            repo_root,
            relative,
            gy_paths=gy_paths,
            issues=issues,
            scope_exclusions=scope_exclusions,
        ):
            allowed.add(relative)
    return allowed


def _allowlisted_non_gy_path(
    repo_root: Path,
    path: str,
    *,
    gy_paths: set[str],
    issues: list[dict[str, Any]] | None,
    scope_exclusions: ScanExclusions,
) -> bool:
    if not _is_committed_artifact_scope_path(
        path,
        scope_exclusions=scope_exclusions,
    ):
        return False
    artifact = repo_root / path
    if not artifact.is_file():
        if issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_output_root_allowlist_file_missing",
                    "path": path,
                }
            )
        return False
    if path in gy_paths or _artifact_has_gy_provenance(artifact):
        if issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_output_root_allowlist_claims_gy_artifact",
                    "path": path,
                }
            )
        return False
    return True


def _public_surface_contract_non_gy_paths(
    repo_root: Path,
    *,
    gy_paths: set[str],
) -> set[str]:
    contract_path = repo_root / "architecture/public_surface/contract.toml"
    if not contract_path.is_file():
        return set()
    try:
        contract = tomllib.loads(contract_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return set()
    allowed: set[str] = {
        "architecture/public_surface/contract.toml",
    }
    public_surface = contract.get("public_surface")
    if isinstance(public_surface, dict):
        for field in ("inventory", "last_mile_shim_caller_report"):
            value = str(public_surface.get(field) or "")
            if value:
                allowed.add(value)
    for package in contract.get("package", []):
        if not isinstance(package, dict):
            continue
        for field in ("readme", "reference_doc"):
            value = str(package.get(field) or "")
            if value:
                allowed.add(value)
    return {path for path in allowed if path not in gy_paths}
