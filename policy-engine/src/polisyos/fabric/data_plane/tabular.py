"""Public fabric tabular module API."""

from __future__ import annotations

from typing import Any, Protocol, cast

import pandas as pd

__all__ = ["decode_arrow_ipc_stream", "payload_to_dataframe", "require_dataframe"]


class _PandasConvertible(Protocol):
    """Narrow connector payloads that expose the pandas conversion contract."""

    def to_pandas(self) -> pd.DataFrame: ...


def decode_arrow_ipc_stream(payload: bytes) -> dict[str, list[Any]]:
    """Decode one Arrow IPC stream to the column mapping consumed by Foundry."""
    import pyarrow as pa

    try:
        table = pa.ipc.open_stream(payload).read_all()
        return cast("dict[str, list[Any]]", table.to_pydict())
    except (OSError, ValueError, pa.ArrowException) as exc:
        raise ValueError("invalid Arrow IPC payload") from exc


def payload_to_dataframe(
    payload: object,
    *,
    allow_dict: bool = False,
) -> pd.DataFrame | None:
    """Best-effort conversion of connector payloads into pandas DataFrame."""
    if isinstance(payload, pd.DataFrame):
        return payload
    if isinstance(payload, list):
        return pd.DataFrame(payload)
    if allow_dict and isinstance(payload, dict):
        return pd.DataFrame(payload)
    if hasattr(payload, "to_pandas"):
        converted = cast("_PandasConvertible", payload).to_pandas()
        return converted if isinstance(converted, pd.DataFrame) else pd.DataFrame(converted)
    return None


def require_dataframe(
    payload: object,
    *,
    allow_dict: bool = False,
    label: str = "payload",
) -> pd.DataFrame:
    """Convert payload to DataFrame or raise ValueError for unsupported types."""
    df = payload_to_dataframe(payload, allow_dict=allow_dict)
    if df is None:
        raise ValueError(f"Unsupported {label} type: {type(payload)}")
    return df
