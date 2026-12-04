"""Open the native DuckDB connection used by reference FTS."""

from __future__ import annotations

import os
from pathlib import Path

import duckdb


def connect_reference_fts() -> duckdb.DuckDBPyConnection:
    """Use a configured offline extension directory for reference FTS when selected."""

    cache = os.environ.get("POLISYOS_DUCKDB_FTS_DIRECTORY")
    if cache is None:
        return duckdb.connect(":memory:")

    directory = Path(cache).resolve(strict=True)
    if not cache or not directory.is_dir():
        raise ValueError("POLISYOS_DUCKDB_FTS_DIRECTORY must name a directory")
    connection = duckdb.connect(
        ":memory:",
        config={
            "extension_directory": str(directory),
            "allow_unsigned_extensions": "false",
            "autoinstall_known_extensions": "false",
            "autoload_known_extensions": "true",
        },
    )
    try:
        connection.execute("SET home_directory = ?", [str(directory)])
    except BaseException:
        connection.close()
        raise
    return connection
