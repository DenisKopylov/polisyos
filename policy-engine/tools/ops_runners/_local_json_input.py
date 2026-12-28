"""Read operator-selected local JSON inputs under finite resource profiles."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from polisyos.core.artifacts import CoreJsonReadLimits, enforce_core_json_structure_bounds

if TYPE_CHECKING:
    import argparse

_PROFILE_SCHEMA_VERSION = "polisyos.cli_local_json_input_limits.v1"
_PROFILE_FIELDS = frozenset(("schema_version", "control", "data"))
_LIMIT_FIELDS = frozenset(("max_bytes", "max_depth", "max_elements", "max_manifest_bytes"))
_READ_CHUNK_BYTES = 64 * 1024


@dataclass(frozen=True, slots=True)
class LocalJsonInputLimits:
    """Independent resource limits for small control and business JSON files."""

    control: CoreJsonReadLimits
    data: CoreJsonReadLimits


DEFAULT_LOCAL_JSON_INPUT_LIMITS = LocalJsonInputLimits(
    control=CoreJsonReadLimits(
        max_bytes=128 * 1024,
        max_depth=64,
        max_elements=20_000,
        max_manifest_bytes=128 * 1024,
    ),
    data=CoreJsonReadLimits(
        max_bytes=32 * 1024 * 1024,
        max_depth=128,
        max_elements=1_000_000,
        max_manifest_bytes=128 * 1024,
    ),
)


class LocalJsonInputRefusalError(ValueError):
    """Refuse a local JSON input before parsing when its file or bounds fail."""


def add_local_json_input_limits_argument(parser: argparse.ArgumentParser) -> None:
    """Add the shared optional operator profile argument to one CLI parser."""
    parser.add_argument(
        "--local-json-input-limits",
        type=Path,
        help=(
            "Operator-selected control/data local JSON byte, depth and element limits; "
            "CAS artifact read limits remain separate"
        ),
    )


def _pairs_without_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    values: dict[str, object] = {}
    for key, value in pairs:
        if key in values:
            raise LocalJsonInputRefusalError("local_json_input_profile_duplicate_key")
        values[key] = value
    return values


def _limits_from_profile(value: object) -> CoreJsonReadLimits:
    if type(value) is not dict or set(value) != _LIMIT_FIELDS:
        raise LocalJsonInputRefusalError("local_json_input_profile_limits_shape_invalid")
    try:
        return CoreJsonReadLimits(**value)
    except (TypeError, ValueError) as exc:
        raise LocalJsonInputRefusalError("local_json_input_profile_limits_invalid") from exc


def local_json_input_limits(path: Path | None = None) -> LocalJsonInputLimits:
    """Select default or operator-provided control/data file limits.

    The profile itself is a control file and is read under the finite default
    control profile before its contents are parsed.
    """
    if path is None:
        return DEFAULT_LOCAL_JSON_INPUT_LIMITS
    raw = read_local_json_bytes(
        path,
        kind="control",
        limits=DEFAULT_LOCAL_JSON_INPUT_LIMITS,
    )
    try:
        payload = json.loads(raw, object_pairs_hook=_pairs_without_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LocalJsonInputRefusalError("local_json_input_profile_json_invalid") from exc
    if (
        type(payload) is not dict
        or set(payload) != _PROFILE_FIELDS
        or payload.get("schema_version") != _PROFILE_SCHEMA_VERSION
    ):
        raise LocalJsonInputRefusalError("local_json_input_profile_shape_invalid")
    return LocalJsonInputLimits(
        control=_limits_from_profile(payload["control"]),
        data=_limits_from_profile(payload["data"]),
    )


def read_local_json_bytes(
    path: Path,
    *,
    kind: Literal["control", "data"],
    limits: LocalJsonInputLimits,
) -> bytes:
    """Read one regular local JSON file with finite byte and structure bounds.

    The file is opened without following symlinks and rejected unless its open
    descriptor names a regular file. At most ``max_bytes + 1`` bytes are read;
    structure limits are checked before the caller invokes a JSON or Pydantic
    parser.
    """
    if not isinstance(path, Path) or type(limits) is not LocalJsonInputLimits:
        raise LocalJsonInputRefusalError("local_json_input_arguments_invalid")
    selected = limits.control if kind == "control" else limits.data
    if kind not in ("control", "data"):
        raise LocalJsonInputRefusalError("local_json_input_kind_invalid")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    descriptor = -1
    try:
        descriptor = os.open(path, flags)
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise LocalJsonInputRefusalError("local_json_input_regular_file_required")
        with os.fdopen(descriptor, "rb", closefd=True) as stream:
            descriptor = -1
            chunks: list[bytes] = []
            remaining = selected.max_bytes + 1
            while remaining:
                chunk = stream.read(min(_READ_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            after = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(after.st_mode)
            or before.st_dev != after.st_dev
            or before.st_ino != after.st_ino
            or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_ctime_ns != after.st_ctime_ns
        ):
            raise LocalJsonInputRefusalError("local_json_input_changed_during_read")
    except LocalJsonInputRefusalError:
        raise
    except OSError as exc:
        raise LocalJsonInputRefusalError("local_json_input_open_failed") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(raw) > selected.max_bytes:
        raise LocalJsonInputRefusalError("local_json_input_max_bytes_exceeded")
    try:
        enforce_core_json_structure_bounds(raw, limits=selected)
    except ValueError as exc:
        raise LocalJsonInputRefusalError("local_json_input_structure_bounds_exceeded") from exc
    return raw


def input_limits_for_args(args: argparse.Namespace) -> LocalJsonInputLimits:
    """Return the once-selected control/data limits attached to a CLI invocation."""
    selected = getattr(args, "_local_json_input_limits", None)
    if selected is None:
        selected = local_json_input_limits(getattr(args, "local_json_input_limits", None))
        args._local_json_input_limits = selected
    if type(selected) is not LocalJsonInputLimits:
        raise LocalJsonInputRefusalError("local_json_input_profile_binding_invalid")
    return selected


def control_json_bytes(args: argparse.Namespace, path: Path) -> bytes:
    """Read one bounded CLI control file under its selected control profile."""
    return read_local_json_bytes(path, kind="control", limits=input_limits_for_args(args))


def data_json_bytes(args: argparse.Namespace, path: Path) -> bytes:
    """Read one bounded CLI business input under its selected data profile."""
    return read_local_json_bytes(path, kind="data", limits=input_limits_for_args(args))
