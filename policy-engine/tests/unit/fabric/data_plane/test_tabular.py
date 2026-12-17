from __future__ import annotations

import pandas as pd
import pytest

from polisyos.fabric.data_plane.tabular import (
    _decode_arrow_ipc_stream,
    payload_to_dataframe,
)


class _FrameConverter:
    def __init__(self, frame: pd.DataFrame) -> None:
        self._frame = frame

    def to_pandas(self) -> pd.DataFrame:
        return self._frame


class _RowsConverter:
    def to_pandas(self) -> list[dict[str, int]]:
        return [{"value": 1}]


def test_payload_to_dataframe_preserves_a_pandas_converter_frame() -> None:
    frame = pd.DataFrame({"value": [1]})

    assert payload_to_dataframe(_FrameConverter(frame)) is frame


def test_payload_to_dataframe_retains_coercion_for_legacy_converter_output() -> None:
    frame = payload_to_dataframe(_RowsConverter())

    assert frame is not None
    assert frame.to_dict(orient="records") == [{"value": 1}]


def test_decode_arrow_ipc_stream_returns_columns_and_rejects_invalid_bytes() -> None:
    pa = pytest.importorskip("pyarrow")
    table = pa.table({"value": [1, None]})
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)

    assert _decode_arrow_ipc_stream(sink.getvalue().to_pybytes()) == {"value": [1, None]}
    with pytest.raises(ValueError, match="invalid Arrow IPC payload"):
        _decode_arrow_ipc_stream(b"not-arrow")
