"""Content-bound rows for newline-delimited event stream snapshots."""

from __future__ import annotations

import json
import math
from typing import Any

from polisyos.core.canon import content_hash
from polisyos.ir.connectors import DataVersion


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("event_stream_duplicate_object_key")
    return result


class EventStreamRows(list[dict[str, Any]]):
    """Parsed event rows bound to the immutable payload and version they came from.

    The list remains mutable for existing dataframe and transform consumers. The raw
    payload and version stay fixed; ``verified_payload`` refuses a cache write if rows
    have since drifted from that payload.
    """

    def __init__(
        self,
        rows: list[dict[str, Any]],
        *,
        raw_payload: bytes,
        version: DataVersion,
    ) -> None:
        super().__init__(rows)
        self._raw_payload = raw_payload
        self._version = version
        self._metadata_locked = True

    def __setattr__(self, name: str, value: object) -> None:
        if getattr(self, "_metadata_locked", False):
            raise AttributeError("event stream payload metadata is immutable")
        super().__setattr__(name, value)

    @property
    def raw_payload(self) -> bytes:
        """Return the exact immutable bytes parsed into these rows."""
        return self._raw_payload

    @property
    def version(self) -> DataVersion:
        """Return the immutable source version bound to ``raw_payload``."""
        return self._version

    @classmethod
    def from_payload(cls, payload: bytes, version: DataVersion) -> EventStreamRows:
        """Parse one JSONL payload after checking its content hash against the version."""
        if not isinstance(payload, bytes):
            raise TypeError("event stream payload must be bytes")
        if not isinstance(version, DataVersion):
            raise TypeError("event stream version must be a DataVersion")

        digest = "sha256:" + content_hash(payload)
        if version.content_hash != digest:
            raise ValueError("event_stream_payload_version_digest_mismatch")

        rows: list[dict[str, Any]] = []
        for line in payload.decode("utf-8").split("\n"):
            raw = line.strip()
            if not raw:
                continue
            message = json.loads(raw, object_pairs_hook=_unique_fields)
            if not isinstance(message, dict):
                message = {"value": message}
            rows.append(message)
        return cls(rows, raw_payload=payload, version=version)

    def verified_payload(self, version: DataVersion) -> bytes:
        """Return the original bytes only while the supplied version and rows match."""
        if version != self.version:
            raise ValueError("event_stream_payload_version_mismatch")
        parsed = EventStreamRows.from_payload(self.raw_payload, version)
        if len(self) != len(parsed) or any(
            not _same_json_value(left, right) for left, right in zip(self, parsed, strict=True)
        ):
            raise ValueError("event_stream_rows_payload_mismatch")
        return self.raw_payload


def _same_json_value(left: object, right: object) -> bool:
    """Compare JSON values recursively without bool/int or NaN equality leaks."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        if not isinstance(right, dict) or left.keys() != right.keys():
            return False
        return all(_same_json_value(left[key], right[key]) for key in left)
    if isinstance(left, list):
        if not isinstance(right, list) or len(left) != len(right):
            return False
        return all(_same_json_value(a, b) for a, b in zip(left, right, strict=True))
    if isinstance(left, float):
        if not isinstance(right, float):
            return False
        if math.isnan(left):
            return math.isnan(right)
        if left == 0.0 and math.copysign(1.0, left) != math.copysign(1.0, right):
            return False
        return left == right
    return left == right


__all__ = ["EventStreamRows"]
