"""Shared helpers for file-like connector families."""

from __future__ import annotations

import io
import os
import stat
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, SupportsIndex, SupportsInt, cast
from urllib.parse import urlparse

import aiohttp
import pandas as pd

from polisyos.core.canon import content_hash
from polisyos.fabric.connectors.base import ConnectionConfig, _safe_local_path
from polisyos.fabric.connectors.contracts import infer_schema
from polisyos.fabric.connectors.http_limits import read_bounded_response_body
from polisyos.ir.connectors import DataVersion, VersionStrategy

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from contextlib import AbstractContextManager
    from typing import BinaryIO


class _RemoteBinaryReader(Protocol):
    def read(self, size: int = -1) -> bytes: ...


class _RemoteFileSystem(Protocol):
    def info(self, path: str) -> Mapping[str, object]: ...


class _FsspecAPI(Protocol):
    def get_fs_token_paths(self, url: str) -> tuple[_RemoteFileSystem, object, list[str]]: ...

    def open(self, url: str, mode: str = "rb") -> AbstractContextManager[_RemoteBinaryReader]: ...


def _load_fsspec() -> _FsspecAPI:
    """Load the optional fsspec module through the narrow typed boundary."""

    return cast("_FsspecAPI", import_module("fsspec"))


def _remote_size_bytes(value: object) -> int:
    """Convert an fsspec size value using the same integer conversions as ``int``."""

    if isinstance(value, (str, bytes, bytearray, SupportsInt, SupportsIndex)):
        return int(value)
    raise TypeError(f"Remote file size does not support integer conversion: {type(value).__name__}")


_DEFAULT_MAX_LOCATION_BYTES = 50 * 1024 * 1024
_DEFAULT_HEADER_PREFIXES = ("X-File-",)


@dataclass(frozen=True, slots=True)
class _BoundedLocalFileSelection:
    root: Path = field(repr=False)
    relative_path: Path = field(repr=False)
    root_identity: tuple[int, int]
    file_identity: tuple[int, int]
    config_fingerprint: str


@dataclass(frozen=True, slots=True)
class _BoundedLocalFileRead:
    stream: BinaryIO = field(repr=False)
    config_fingerprint: str


_BOUNDED_LOCAL_FILE_READ: ContextVar[_BoundedLocalFileRead | None] = ContextVar(
    "fabric_bounded_local_file_read", default=None
)


def _capture_bounded_local_file(
    *,
    approved_root: Path,
    resolved_file: Path,
    config_fingerprint: str,
) -> _BoundedLocalFileSelection:
    """Bind identities at the approved root and resolved local file."""
    try:
        root_stat = approved_root.stat(follow_symlinks=False)
        file_stat = resolved_file.stat(follow_symlinks=False)
    except OSError as exc:
        raise ValueError("fabric_fetch_capture_local_path_unreadable") from exc
    if not stat.S_ISDIR(root_stat.st_mode):
        raise ValueError("fabric_fetch_capture_local_root_changed")
    if not stat.S_ISREG(file_stat.st_mode):
        raise ValueError("fabric_fetch_capture_local_path_not_file")
    return _BoundedLocalFileSelection(
        root=approved_root,
        relative_path=resolved_file.relative_to(approved_root),
        root_identity=(root_stat.st_dev, root_stat.st_ino),
        file_identity=(file_stat.st_dev, file_stat.st_ino),
        config_fingerprint=config_fingerprint,
    )


def _strip_internal_headers(
    headers: dict[str, str], *, prefixes: tuple[str, ...]
) -> dict[str, str]:
    return {
        key: value
        for key, value in headers.items()
        if not any(key.startswith(prefix) for prefix in prefixes)
    }


def infer_file_format(location: str, explicit_format: str | None = None) -> str:
    """Infer file format from explicit config or location suffix."""

    if explicit_format:
        return explicit_format.strip().lower()

    path = urlparse(location).path or location
    suffix = Path(path).suffix.lower()
    if suffix in {".csv"}:
        return "csv"
    if suffix in {".jsonl", ".ndjson"}:
        return "jsonl"
    if suffix in {".parquet"}:
        return "parquet"
    if suffix in {".xls", ".xlsx"}:
        return "excel"
    if suffix in {".geojson", ".json"}:
        return "geojson" if suffix == ".geojson" else "jsonl"
    raise ValueError(f"Could not infer dataset format from location {location!r}")


def parse_file_config(config: ConnectionConfig) -> dict[str, str]:
    headers = dict(config.headers)
    return {
        "format": headers.get("X-File-Format", ""),
        "encoding": headers.get("X-File-Encoding", "utf-8"),
        "delimiter": headers.get("X-File-Delimiter", ","),
        "sheet_name": headers.get("X-File-Sheet", "0"),
    }


def _configured_max_bytes(config: ConnectionConfig, *, prefixes: tuple[str, ...]) -> int:
    headers = dict(config.headers)
    for prefix in prefixes:
        header_name = f"{prefix}MaxBytes"
        if header_name not in headers:
            continue
        raw = headers[header_name]
        if not isinstance(raw, str):
            raise ValueError(f"{header_name} must be a positive integer")
        try:
            value = int(raw)
        except ValueError as exc:
            raise ValueError(f"{header_name} must be a positive integer") from exc
        if value <= 0:
            raise ValueError(f"{header_name} must be a positive integer")
        return value
    return _DEFAULT_MAX_LOCATION_BYTES


def _ensure_byte_limit(size: int, *, max_bytes: int, location: str) -> None:
    if size > max_bytes:
        raise ValueError(f"Data source {location!r} exceeds safe byte limit ({size} > {max_bytes})")


@contextmanager
def _bind_bounded_local_file_read(
    selection: _BoundedLocalFileSelection, config: ConnectionConfig
) -> Iterator[None]:
    """Open the selected regular file under its approved root for one capture."""
    if config.cache_scope_fingerprint != selection.config_fingerprint:
        raise ValueError("fabric_fetch_capture_local_config_changed")
    url = str(config.url)
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"", "file"} or parsed.netloc:
        raise ValueError("fabric_fetch_capture_nonlocal_locator")
    directory_only = getattr(os, "O_DIRECTORY", 0)
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    nonblocking = getattr(os, "O_NONBLOCK", 0)
    if not (directory_only and no_follow and nonblocking and os.open in os.supports_dir_fd):
        raise ValueError("fabric_fetch_capture_local_open_unavailable")
    directory_flags = os.O_RDONLY | directory_only | no_follow
    with ExitStack() as opened:
        try:
            directory = os.open(selection.root, directory_flags)
            opened.callback(os.close, directory)
            root_stat = os.fstat(directory)
            if (root_stat.st_dev, root_stat.st_ino) != selection.root_identity:
                raise ValueError("fabric_fetch_capture_local_root_changed")
            if (
                _safe_local_path(url, scheme=scheme).resolve(strict=True)
                != selection.root / selection.relative_path
            ):
                raise ValueError("fabric_fetch_capture_local_path_changed")
            for part in selection.relative_path.parts[:-1]:
                directory = os.open(part, directory_flags, dir_fd=directory)
                opened.callback(os.close, directory)
            descriptor = os.open(
                selection.relative_path.name,
                os.O_RDONLY | no_follow | nonblocking,
                dir_fd=directory,
            )
            opened.callback(os.close, descriptor)
            file_stat = os.fstat(descriptor)
        except OSError as exc:
            raise ValueError("fabric_fetch_capture_local_path_unreadable") from exc
        if not stat.S_ISREG(file_stat.st_mode):
            raise ValueError("fabric_fetch_capture_local_path_not_file")
        if (file_stat.st_dev, file_stat.st_ino) != selection.file_identity:
            raise ValueError("fabric_fetch_capture_local_path_changed")
        _ensure_byte_limit(
            file_stat.st_size,
            max_bytes=_configured_max_bytes(config, prefixes=_DEFAULT_HEADER_PREFIXES),
            location=url,
        )
        stream = opened.enter_context(os.fdopen(descriptor, "rb", closefd=False))
        token = _BOUNDED_LOCAL_FILE_READ.set(
            _BoundedLocalFileRead(stream=stream, config_fingerprint=selection.config_fingerprint)
        )
        try:
            yield
        finally:
            _BOUNDED_LOCAL_FILE_READ.reset(token)


async def read_location_bytes(
    config: ConnectionConfig, *, prefixes: tuple[str, ...] = _DEFAULT_HEADER_PREFIXES
) -> tuple[bytes, dict[str, str]]:
    """Read bytes from file/http(s) locations without eager heavy imports."""

    url = str(config.url)
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    max_bytes = _configured_max_bytes(config, prefixes=prefixes)
    bounded = _BOUNDED_LOCAL_FILE_READ.get()
    if bounded is not None or scheme in {"", "file"}:
        if bounded is None:
            path = _safe_local_path(url, scheme=scheme)
            file_stat = path.stat()
            _ensure_byte_limit(file_stat.st_size, max_bytes=max_bytes, location=url)
            data = path.read_bytes()
            _ensure_byte_limit(len(data), max_bytes=max_bytes, location=url)
        else:
            if config.cache_scope_fingerprint != bounded.config_fingerprint:
                raise ValueError("fabric_fetch_capture_local_config_changed")
            file_stat = os.fstat(bounded.stream.fileno())
            _ensure_byte_limit(file_stat.st_size, max_bytes=max_bytes, location=url)
            bounded.stream.seek(0)
            data = bounded.stream.read(file_stat.st_size + 1)
            if len(data) != file_stat.st_size:
                raise ValueError("fabric_fetch_capture_local_file_size_changed")
        return data, {
            "Last-Modified": datetime.fromtimestamp(
                file_stat.st_mtime,
                tz=UTC,
            ).isoformat(),
        }
    if scheme in {"s3", "gs", "gcs", "az", "azure", "abfs", "adl"}:
        try:
            fsspec = _load_fsspec()
        except ModuleNotFoundError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError(
                f"Reading {scheme}:// locations requires optional dependency 'fsspec'"
            ) from exc

        headers: dict[str, str] = {}
        try:
            fs, _token, paths = fsspec.get_fs_token_paths(url)
            info = fs.info(paths[0])
            size = info.get("size") or info.get("Size")
            if size is not None:
                _ensure_byte_limit(_remote_size_bytes(size), max_bytes=max_bytes, location=url)
            etag = info.get("etag") or info.get("ETag")
            modified = (
                info.get("LastModified")
                or info.get("last_modified")
                or info.get("mtime")
                or info.get("updated")
            )
            if etag:
                headers["ETag"] = str(etag)
            if modified:
                headers["Last-Modified"] = str(modified)
        except Exception:
            headers = {}
        with fsspec.open(url, "rb") as handle:
            data = handle.read(max_bytes + 1)
        _ensure_byte_limit(len(data), max_bytes=max_bytes, location=url)
        return data, headers

    transport_headers = _strip_internal_headers(dict(config.headers), prefixes=prefixes)
    timeout = aiohttp.ClientTimeout(total=config.timeout_seconds)
    async with (
        aiohttp.ClientSession(timeout=timeout) as session,
        session.get(url, headers=transport_headers) as response,
    ):
        response.raise_for_status()
        data = await read_bounded_response_body(
            response,
            connector_id="files.location",
            url=url,
            max_response_bytes=max_bytes,
            max_decompressed_bytes=max_bytes,
        )
        return data, dict(response.headers)


def dataframe_from_bytes(
    data: bytes,
    *,
    location: str,
    format_name: str,
    encoding: str = "utf-8",
    delimiter: str = ",",
    sheet_name: str = "0",
) -> pd.DataFrame:
    """Parse supported tabular formats into a DataFrame."""

    fmt = infer_file_format(location, format_name)
    if fmt == "csv":
        return pd.read_csv(io.BytesIO(data), encoding=encoding, delimiter=delimiter)
    if fmt == "jsonl":
        return pd.read_json(io.BytesIO(data), lines=True)
    if fmt == "parquet":
        return pd.read_parquet(io.BytesIO(data))
    if fmt == "excel":
        parsed_sheet: int | str = int(sheet_name) if str(sheet_name).isdigit() else sheet_name
        return pd.read_excel(io.BytesIO(data), sheet_name=parsed_sheet)
    raise ValueError(f"unsupported file format {fmt!r}")


def schema_dict_from_dataframe(
    dataframe: pd.DataFrame,
    *,
    schema_id: str,
    extras: dict[str, object] | None = None,
) -> dict[str, object]:
    schema = infer_schema(dataframe, schema_id=schema_id)
    payload: dict[str, object] = {
        "schema_id": schema.schema_id,
        "version": str(schema.version),
        "fields": [
            {
                "name": field.name,
                "field_id": field.stable_id,
                "data_type": field.data_type.value,
                "nullable": field.nullable,
                "semantic_type": field.semantic_type.value if field.semantic_type else None,
            }
            for field in schema.fields
        ],
    }
    if extras:
        payload.update(extras)
    return payload


def content_version(
    *,
    data: bytes,
    etag: str | None = None,
    last_modified: str | None = None,
) -> DataVersion:
    """Build a version envelope preferring transport-native version hints."""

    now = datetime.now(UTC)
    digest = "sha256:" + content_hash(data)
    if etag:
        return DataVersion(
            strategy=VersionStrategy.ETAG,
            value=etag,
            timestamp=now,
            content_hash=digest,
        )
    if last_modified:
        return DataVersion(
            strategy=VersionStrategy.TIMESTAMP,
            value=last_modified,
            timestamp=now,
            content_hash=digest,
        )
    return DataVersion(
        strategy=VersionStrategy.CONTENT_HASH,
        value=digest,
        timestamp=now,
        content_hash=digest,
    )


__all__ = [
    "content_version",
    "dataframe_from_bytes",
    "infer_file_format",
    "parse_file_config",
    "read_location_bytes",
    "schema_dict_from_dataframe",
]
