"""Exact filesystem source identity support for causal method boundaries.

Catalog methods decide whether observed source hashes match their registered
profile. This adapter supplies canonical, origin-checked file bytes and binds the
adapter implementation itself into each returned source identity.
"""

from __future__ import annotations

import hashlib
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Protocol


class _PathLike(Protocol):
    """A string path or an object accepted by the operating-system path API."""

    def __fspath__(self) -> str: ...


class SourceIdentityError(ValueError):
    """A source path, loaded module origin, or file snapshot is not established."""


@dataclass(frozen=True, slots=True)
class LoadedSourceIdentity:
    """Canonical source bytes and provenance for one loaded Python module."""

    module_name: str
    canonical_path: str
    source_bytes: bytes
    source_sha256: str
    helper_source_sha256: str


def read_source_file(path: str | _PathLike) -> bytes:
    """Read one canonical, absolute regular source file with a stable stat witness."""
    resolved = _canonical_file_path(path)
    return _read_stable_bytes(resolved)


def read_loaded_module_source(module: ModuleType) -> LoadedSourceIdentity:
    """Read source only after the loaded module and import spec name the same file."""
    if not isinstance(module, ModuleType):
        raise SourceIdentityError("loaded_source_module_type_invalid")
    module_name = module.__name__
    module_file = getattr(module, "__file__", None)
    spec = getattr(module, "__spec__", None)
    spec_origin = getattr(spec, "origin", None)
    if not isinstance(module_name, str) or not module_name:
        raise SourceIdentityError("loaded_source_module_name_missing")
    if not isinstance(module_file, str) or not isinstance(spec_origin, str):
        raise SourceIdentityError("loaded_source_module_origin_missing")
    module_path = _canonical_file_path(module_file)
    spec_path = _canonical_file_path(spec_origin)
    if module_path != spec_path or module_path.suffix != ".py":
        raise SourceIdentityError("loaded_source_module_origin_mismatch")
    source_bytes = _read_stable_bytes(module_path)
    return LoadedSourceIdentity(
        module_name=module_name,
        canonical_path=module_path.as_posix(),
        source_bytes=source_bytes,
        source_sha256=hashlib.sha256(source_bytes).hexdigest(),
        helper_source_sha256=source_identity_helper_sha256(),
    )


def read_loaded_callable_source(value: object) -> LoadedSourceIdentity:
    """Read the defining module source and verify the callable code filename too."""
    module_name = getattr(value, "__module__", None)
    if not isinstance(module_name, str) or not module_name:
        raise SourceIdentityError("loaded_source_callable_module_missing")
    module = sys.modules.get(module_name)
    if not isinstance(module, ModuleType):
        raise SourceIdentityError("loaded_source_callable_module_unloaded")
    identity = read_loaded_module_source(module)
    code = getattr(value, "__code__", None)
    code_filename = getattr(code, "co_filename", None)
    if code_filename is not None:
        code_path = _canonical_file_path(code_filename)
        if code_path != Path(identity.canonical_path):
            raise SourceIdentityError("loaded_source_callable_origin_mismatch")
    return identity


def canonical_source_root(path: str | _PathLike) -> str:
    """Return one existing directory's canonical absolute spelling."""
    try:
        root = Path(path).resolve(strict=True)
    except (OSError, RuntimeError, TypeError) as exc:
        raise SourceIdentityError("source_root_unavailable") from exc
    if not root.is_dir():
        raise SourceIdentityError("source_root_not_directory")
    return root.as_posix()


def canonical_source_path(root: str | _PathLike, relative_path: str) -> str:
    """Resolve one canonical relative source path beneath an appointed root."""
    if not isinstance(relative_path, str):
        raise SourceIdentityError("source_relative_path_invalid")
    parts = relative_path.split("/")
    if (
        not relative_path
        or relative_path.startswith("/")
        or "\\" in relative_path
        or any(part in {"", ".", ".."} for part in parts)
    ):
        raise SourceIdentityError("source_relative_path_invalid")
    resolved_root = Path(canonical_source_root(root))
    resolved_file = _canonical_file_path(resolved_root.joinpath(*parts))
    if resolved_file == resolved_root or resolved_root not in resolved_file.parents:
        raise SourceIdentityError("source_path_escapes_root")
    return resolved_file.as_posix()


def source_identity_helper_sha256() -> str:
    """Hash this adapter's exact installed source so consumers can bind its behavior."""
    try:
        source_path = _canonical_file_path(__file__)
        source_bytes = _read_stable_bytes(source_path)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise SourceIdentityError("source_identity_helper_unavailable") from exc
    return hashlib.sha256(source_bytes).hexdigest()


def _canonical_file_path(path: str | _PathLike) -> Path:
    try:
        candidate = Path(path)
        if not candidate.is_absolute():
            raise SourceIdentityError("source_path_not_absolute")
        resolved = candidate.resolve(strict=True)
    except SourceIdentityError:
        raise
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise SourceIdentityError("source_file_unavailable") from exc
    if not resolved.is_file():
        raise SourceIdentityError("source_path_not_regular_file")
    return resolved


def _read_stable_bytes(path: Path) -> bytes:
    try:
        before = path.stat()
        payload = path.read_bytes()
        after = path.stat()
    except (OSError, RuntimeError) as exc:
        raise SourceIdentityError("source_file_read_failed") from exc
    before_identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    after_identity = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
    if before_identity != after_identity or len(payload) != after.st_size:
        raise SourceIdentityError("source_file_changed_during_read")
    return payload
