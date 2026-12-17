"""Reconcile an installed wheel target without executing its code."""

from __future__ import annotations

import base64
import configparser
import csv
import hashlib
import importlib.metadata as importlib_metadata
import io
import json
import os
import posixpath
import re
import stat
from email.parser import Parser
from pathlib import Path, PurePosixPath
from typing import Any

from tools.lib.fs import admitted_file_digest, admitted_read_bytes, measure_file_reads

_EXPECTED_NAME = "policy-engine"
_LIMITS = [
    "importlib.metadata internals and distribution discovery are not observed by the explicit file-read receipt; their results are reconciled against the selected .dist-info files and RECORD.",
    "No installed module or entry-point target is imported or executed; runtime import precedence and plugin behavior remain outside this static target inventory.",
    "This target inventory does not establish source-to-wheel parity; that is a separate build/install check.",
    "Directory names and file metadata are enumerated with scandir/stat and bound by a separate deterministic inventory digest, not by content-read receipts.",
]


def _canonical_name(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


def _relative(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _record_path(value: str) -> str:
    if not value or "\x00" in value or "\\" in value:
        raise ValueError("empty, NUL or backslash path")
    if value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        raise ValueError("absolute or drive-qualified path")
    normalized = posixpath.normpath(value)
    if normalized in {"", ".", ".."} or normalized.startswith("../"):
        raise ValueError("path escapes the install target")
    parts = PurePosixPath(normalized).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("non-canonical path")
    return "/".join(parts)


def _plain_regular(path: Path, root: Path) -> tuple[bool, str | None]:
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False, "path is outside the install target"
    if not relative.parts:
        return False, "target is the install root"
    current = root
    for index, part in enumerate(relative.parts):
        current = current / part
        try:
            observed = current.lstat()
        except OSError as error:
            return False, f"{type(error).__name__} while checking {relative.as_posix()}"
        if stat.S_ISLNK(observed.st_mode):
            return False, f"symlink in installed path {relative.as_posix()}"
        if index < len(relative.parts) - 1 and not stat.S_ISDIR(observed.st_mode):
            return False, f"non-directory parent in installed path {relative.as_posix()}"
        if index == len(relative.parts) - 1 and not stat.S_ISREG(observed.st_mode):
            return False, f"non-regular installed file {relative.as_posix()}"
    return True, None


def _inventory(
    root: Path, result: dict[str, Any]
) -> tuple[dict[str, os.stat_result], set[str], bool]:
    leaves: dict[str, os.stat_result] = {}
    directories: set[str] = set()
    complete = True

    def visit(directory: Path) -> None:
        nonlocal complete
        try:
            with os.scandir(directory) as entries:
                observed_entries = sorted(entries, key=lambda entry: entry.name)
        except OSError as error:
            complete = False
            relative = "." if directory == root else _relative(directory, root)
            result["errors"].append(
                f"directory enumeration failed at {relative}: {type(error).__name__}"
            )
            return
        for entry in observed_entries:
            path = Path(entry.path)
            relative = _relative(path, root)
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as error:
                complete = False
                result["errors"].append(
                    f"entry metadata read failed at {relative}: {type(error).__name__}"
                )
                continue
            if stat.S_ISDIR(info.st_mode):
                directories.add(relative)
                visit(path)
            else:
                leaves[relative] = info
                if not stat.S_ISREG(info.st_mode):
                    result["failures"].append(f"installed leaf is not a regular file: {relative}")

    visit(root)
    folded: dict[str, str] = {}
    for relative in sorted((*directories, *leaves)):
        key = relative.casefold()
        previous = folded.get(key)
        if previous is not None and previous != relative:
            result["failures"].append(f"case-insensitive path collision: {previous} and {relative}")
        else:
            folded[key] = relative
    return leaves, directories, complete


def _read_bytes(path: Path, root: Path, result: dict[str, Any]) -> bytes | None:
    relative = _relative(path, root)
    regular, reason = _plain_regular(path, root)
    if not regular:
        result["errors"].append(f"cannot read {relative}: {reason}")
        return None
    try:
        return admitted_read_bytes(path, root)
    except (OSError, ValueError) as error:
        result["errors"].append(f"cannot read {relative}: {type(error).__name__}")
        return None


def _distribution_entries(
    distribution: Any, dist_info: Path, root: Path, result: dict[str, Any]
) -> dict[str, dict[str, str]]:
    entries: dict[str, dict[str, str]] = {}
    entry_file = dist_info / "entry_points.txt"
    direct: dict[str, dict[str, str]] = {}
    direct_valid = True
    if entry_file.exists():
        raw = _read_bytes(entry_file, root, result)
        if raw is None:
            direct_valid = False
        else:
            try:
                parser = configparser.ConfigParser(interpolation=None, strict=True)
                parser.optionxform = str
                parser.read_string(raw.decode("utf-8"))
                if parser.defaults():
                    raise ValueError("DEFAULT entry-point values are not permitted")
                folded_names: dict[tuple[str, str], str] = {}
                for group in parser.sections():
                    names: dict[str, str] = {}
                    for name, target in parser.items(group, raw=True):
                        key = (group.casefold(), name.casefold())
                        previous = folded_names.get(key)
                        if previous is not None:
                            result["failures"].append(
                                f"duplicate or ambiguous entry-point name in {group}: {previous} and {name}"
                            )
                        else:
                            folded_names[key] = name
                        names[name] = target.strip()
                    direct[group] = names
            except (configparser.Error, UnicodeError, ValueError) as error:
                direct_valid = False
                result["failures"].append(f"entry_points.txt is malformed: {type(error).__name__}")

    try:
        observed_rows = list(distribution.entry_points)
    except Exception as error:
        result["errors"].append(f"importlib entry-point discovery failed: {type(error).__name__}")
        observed_rows = []
        direct_valid = False
    folded_observed: dict[tuple[str, str], str] = {}
    for row in observed_rows:
        group, name, target = str(row.group), str(row.name), str(row.value)
        key = (group.casefold(), name.casefold())
        previous = folded_observed.get(key)
        if previous is not None:
            result["failures"].append(
                f"importlib reports duplicate or ambiguous entry point: {group}/{previous} and {name}"
            )
        else:
            folded_observed[key] = name
        group_entries = entries.setdefault(group, {})
        if name in group_entries:
            result["failures"].append(f"importlib reports duplicate entry point: {group}/{name}")
        else:
            group_entries[name] = target
    if direct_valid and direct != entries:
        result["failures"].append(
            "entry_points.txt and isolated importlib metadata discovery disagree"
        )
    return entries


def installed_distribution(root: Path) -> dict[str, object]:
    """Verify a dedicated installed target against its own distribution metadata.

    Args:
        root: Dedicated installation target containing the installed wheel files.

    Returns:
        A JSON-serializable reconciliation with the full leaf-path denominator,
        verified RECORD hashes, entry points, explicit read receipts, failures,
        errors, and named unresolved boundaries.
    """
    result: dict[str, Any] = {
        "paths": [],
        "hashes": {},
        "entries": {},
        "failures": [],
        "scope_limits": list(_LIMITS),
        "unresolved": [],
        "errors": [],
        "reads": [],
        "complete": False,
    }
    supplied_root = Path(root)
    try:
        root_lstat = supplied_root.lstat()
    except OSError as error:
        result["errors"].append(f"install target is unreadable: {type(error).__name__}")
        return result
    if stat.S_ISLNK(root_lstat.st_mode) or not stat.S_ISDIR(root_lstat.st_mode):
        result["failures"].append("install target must be a real directory, not a symlink")
        return result
    try:
        admitted_root = supplied_root.resolve(strict=True)
    except OSError as error:
        result["errors"].append(f"install target cannot be resolved: {type(error).__name__}")
        return result

    with measure_file_reads(admitted_root) as measurement:
        leaves, directories, inventory_complete = _inventory(admitted_root, result)
        paths = sorted(leaves)
        result["paths"] = paths
        inventory_material = [
            [name, stat.S_IFMT(leaves[name].st_mode), leaves[name].st_size] for name in paths
        ]
        inventory_bytes = json.dumps(
            inventory_material, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        result["reads"].append(
            {
                "path": ".",
                "sha256": hashlib.sha256(inventory_bytes).hexdigest(),
                "operation": "leaf_path_inventory",
                "complete": inventory_complete,
            }
        )

        dist_info_names = sorted(
            name for name in directories if "/" not in name and name.endswith(".dist-info")
        )
        if len(dist_info_names) != 1:
            result["failures"].append(
                f"expected exactly one root .dist-info directory, found {len(dist_info_names)}"
            )
        dist_info = admitted_root / dist_info_names[0] if len(dist_info_names) == 1 else None
        if dist_info is not None:
            metadata_path = dist_info / "METADATA"
            metadata_bytes = _read_bytes(metadata_path, admitted_root, result)
        else:
            metadata_bytes = None

        expected_version: str | None = None
        if metadata_bytes is not None:
            try:
                message = Parser().parsestr(metadata_bytes.decode("utf-8"))
                names = message.get_all("Name", [])
                versions = message.get_all("Version", [])
                if len(names) != 1 or _canonical_name(names[0]) != _EXPECTED_NAME:
                    result["failures"].append(
                        "installed METADATA must declare exactly one policy-engine Name"
                    )
                if len(versions) != 1 or not versions[0].strip():
                    result["failures"].append(
                        "installed METADATA must declare exactly one non-empty Version"
                    )
                else:
                    expected_version = versions[0].strip()
            except (UnicodeError, ValueError) as error:
                result["failures"].append(
                    f"installed METADATA is malformed: {type(error).__name__}"
                )

        discovered: list[Any] = []
        try:
            discovered = list(importlib_metadata.distributions(path=[os.fspath(admitted_root)]))
        except Exception as error:
            result["errors"].append(
                f"isolated importlib distribution discovery failed: {type(error).__name__}"
            )
        selected = None
        if len(discovered) != 1:
            result["failures"].append(
                f"expected exactly one distribution in the explicit target path, found {len(discovered)}"
            )
        elif dist_info is not None:
            selected = discovered[0]
            observed_path = getattr(selected, "_path", None)
            try:
                exact_path = (
                    Path(observed_path).resolve(strict=True) if observed_path is not None else None
                )
            except (OSError, TypeError, ValueError):
                exact_path = None
            if exact_path != dist_info.resolve(strict=True):
                result["failures"].append(
                    "isolated importlib distribution does not bind to the single target .dist-info"
                )
            try:
                names = selected.metadata.get_all("Name", [])
                version = str(selected.version)
                if (
                    len(names) != 1
                    or _canonical_name(names[0]) != _EXPECTED_NAME
                    or expected_version is None
                    or version != expected_version
                ):
                    result["failures"].append(
                        "isolated importlib distribution identity differs from METADATA"
                    )
            except Exception as error:
                result["errors"].append(
                    f"isolated distribution identity read failed: {type(error).__name__}"
                )

        record_names: set[str] = set()
        if dist_info is not None:
            record_path = dist_info / "RECORD"
            record_bytes = _read_bytes(record_path, admitted_root, result)
        else:
            record_path = None
            record_bytes = None
        if record_bytes is not None and record_path is not None:
            try:
                text = record_bytes.decode("utf-8")
                rows = list(csv.reader(io.StringIO(text, newline="")))
                if not rows:
                    raise ValueError("empty RECORD")
                normalized_rows: dict[str, tuple[str, str]] = {}
                raw_names: set[str] = set()
                for row in rows:
                    if len(row) != 3:
                        raise ValueError("RECORD row must have exactly three fields")
                    raw_name, digest, size = row
                    if raw_name in raw_names:
                        result["failures"].append(f"duplicate RECORD path: {raw_name}")
                        continue
                    raw_names.add(raw_name)
                    try:
                        name = _record_path(raw_name)
                    except ValueError as error:
                        result["failures"].append(f"unsafe RECORD path {raw_name!r}: {error}")
                        continue
                    if name in normalized_rows:
                        result["failures"].append(f"multiple RECORD paths resolve to {name}")
                        continue
                    normalized_rows[name] = (digest, size)
                record_names = set(normalized_rows)
                self_name = _relative(record_path, admitted_root)
                if normalized_rows.get(self_name) != ("", ""):
                    result["failures"].append("RECORD must contain one unhashed self row")
                if any(
                    name != self_name and (not digest or not size)
                    for name, (digest, size) in normalized_rows.items()
                ):
                    result["failures"].append(
                        "only the RECORD self row may omit its digest and size"
                    )

                verified: dict[str, str] = {}
                for name, (expected_digest, expected_size) in sorted(normalized_rows.items()):
                    if name == self_name:
                        continue
                    path = admitted_root.joinpath(*PurePosixPath(name).parts)
                    regular, reason = _plain_regular(path, admitted_root)
                    if not regular:
                        result["errors"].append(f"RECORD member {name} is unavailable: {reason}")
                        continue
                    try:
                        before = path.lstat()
                        _mode, actual_digest = admitted_file_digest(path, admitted_root)
                        after = path.lstat()
                    except (OSError, ValueError) as error:
                        result["errors"].append(
                            f"RECORD member {name} could not be hashed: {type(error).__name__}"
                        )
                        continue
                    if (
                        before.st_dev != after.st_dev
                        or before.st_ino != after.st_ino
                        or before.st_size != after.st_size
                        or before.st_mtime_ns != after.st_mtime_ns
                        or before.st_ctime_ns != after.st_ctime_ns
                    ):
                        result["errors"].append(f"RECORD member changed while being read: {name}")
                        continue
                    try:
                        canonical_size = (
                            str(int(expected_size)) == expected_size and int(expected_size) >= 0
                        )
                    except ValueError:
                        canonical_size = False
                    actual_size = after.st_size
                    digest_value = "sha256=" + base64.urlsafe_b64encode(
                        bytes.fromhex(actual_digest)
                    ).decode("ascii").rstrip("=")
                    if not re.fullmatch(r"sha256=[A-Za-z0-9_-]{43}", expected_digest):
                        result["failures"].append(
                            f"RECORD member has an unsupported digest: {name}"
                        )
                    elif expected_digest != digest_value:
                        result["failures"].append(f"RECORD hash mismatch: {name}")
                    elif not canonical_size or int(expected_size) != actual_size:
                        result["failures"].append(f"RECORD size mismatch: {name}")
                    else:
                        verified[name] = actual_digest
                result["hashes"] = verified
            except (csv.Error, UnicodeError, ValueError) as error:
                result["failures"].append(f"installed RECORD is malformed: {type(error).__name__}")

        actual_names = set(leaves)
        # uv creates an empty target lock beside (not inside) the distribution.
        # Keep the leaf in the physical denominator and bind both its emptiness
        # and the installer's verified RECORD row before allowing this exception.
        controls = set()
        if dist_info is not None and ".lock" in actual_names - record_names:
            installer = _relative(dist_info / "INSTALLER", admitted_root)
            lock = leaves[".lock"]
            if (
                stat.S_ISREG(lock.st_mode)
                and lock.st_nlink == 1
                and lock.st_size == 0
                and result["hashes"].get(installer) == hashlib.sha256(b"uv").hexdigest()
                and _read_bytes(admitted_root / ".lock", admitted_root, result) == b""
            ):
                controls.add(".lock")
        result["installer_controls"] = sorted(controls)
        for name in sorted(actual_names - record_names - controls):
            result["failures"].append(f"installed leaf is not recorded: {name}")
        for name in sorted(record_names - actual_names):
            result["failures"].append(f"RECORD member is absent from the disk inventory: {name}")

        if selected is not None and record_bytes is not None:
            try:
                reported_files = selected.files
                if reported_files is None:
                    result["failures"].append("importlib metadata has no installed file inventory")
                else:
                    reported_names: set[str] = set()
                    for item in reported_files:
                        try:
                            name = _record_path(str(item).replace("\\", "/"))
                        except ValueError as error:
                            result["failures"].append(
                                f"importlib reports an unsafe file path: {error}"
                            )
                            continue
                        if name in reported_names:
                            result["failures"].append(
                                f"importlib reports a duplicate file path: {name}"
                            )
                        reported_names.add(name)
                    if reported_names != record_names:
                        result["failures"].append(
                            "importlib installed files and parsed RECORD disagree"
                        )
            except Exception as error:
                result["errors"].append(
                    f"importlib RECORD inventory read failed: {type(error).__name__}"
                )

        entries: dict[str, dict[str, str]] = {}
        if selected is not None and dist_info is not None:
            entries = _distribution_entries(selected, dist_info, admitted_root, result)
        result["entries"] = entries

        root_directories = {name for name in directories if "/" not in name}
        allowed_roots = {"polisyos", "tools"}
        if dist_info is not None:
            allowed_roots.add(dist_info.name)
        scripts = entries.get("console_scripts", {})
        expected_wrappers: set[str] = set()
        for name in scripts:
            if not name or name in {".", ".."} or "/" in name or "\\" in name or "\x00" in name:
                result["failures"].append(f"unsafe console-script name: {name!r}")
            else:
                expected_wrappers.add(name)
        if expected_wrappers:
            allowed_roots.add("bin")
        for required in ("polisyos", "tools"):
            if required not in root_directories:
                result["failures"].append(
                    f"installed target is missing required directory: {required}"
                )
        for relative in sorted((directories | actual_names) - controls):
            first = relative.split("/", 1)[0]
            if first not in allowed_roots:
                result["failures"].append(f"unexpected top-level install path: {relative}")
        ancestors = {
            "/".join(PurePosixPath(name).parts[:index])
            for name in actual_names
            for index in range(1, len(PurePosixPath(name).parts))
        }
        for directory in sorted(directories - ancestors):
            result["failures"].append(f"empty or unbound installed directory: {directory}")
        if expected_wrappers:
            if "bin" not in root_directories:
                result["failures"].append("console scripts are declared but target/bin is missing")
            actual_wrappers = {
                name.removeprefix("bin/")
                for name in actual_names
                if name.startswith("bin/") and "/" not in name.removeprefix("bin/")
            }
            if actual_wrappers != expected_wrappers:
                result["failures"].append(
                    "target/bin files do not match declared console-script names"
                )
            if any(name.startswith("bin/") and name.count("/") != 1 for name in actual_names):
                result["failures"].append("target/bin contains a nested or unexpected path")
        elif any(name.startswith("bin/") for name in actual_names):
            result["failures"].append("target/bin contains files without declared console scripts")

        snapshot = measurement.snapshot(
            complete_verdict=inventory_complete and not result["errors"]
        )
        for operation in snapshot["inputs"]:
            receipt: dict[str, object] = {
                "path": operation["path"],
                "operation": operation["operation"],
            }
            if operation.get("status") == "read":
                digest = operation.get("sha256", operation.get("text_sha256"))
                if digest is not None:
                    receipt["sha256"] = digest
            else:
                receipt["error"] = operation.get("error", operation.get("status", "unresolved"))
            result["reads"].append(receipt)
        result["complete"] = inventory_complete and not result["errors"]
    return result
