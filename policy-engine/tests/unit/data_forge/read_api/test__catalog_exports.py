"""Exercise the Catalog export table through its cold public module."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_catalog_profile_export_preserves_lazy_exact_owner() -> None:
    root = Path(__file__).resolve().parents[4]
    script = """
import sys
from polisyos.data_forge.read_api import catalog
from polisyos.data_forge.read_api._catalog_exports import CATALOG_EXPORTS

assert catalog._EXPORTS is CATALOG_EXPORTS
assert "validate_catalog_run_profile" in catalog.__all__
assert "validate_catalog_run_profile" in dir(catalog)
assert "polisyos.data_forge.domains.catalog.selection" not in sys.modules
assert {"dagster", "duckdb", "jax", "numpy", "pandas", "torch"}.isdisjoint(sys.modules)

validate = catalog.validate_catalog_run_profile
from polisyos.data_forge.domains.catalog.selection import (
    CatalogSelectionError,
    validate_catalog_run_profile,
)
assert validate is validate_catalog_run_profile
assert catalog.validate_catalog_run_profile is validate
assert validate("prod_core_blocking") == "prod_core_blocking"
try:
    validate("foreign_catalog_profile")
except CatalogSelectionError as error:
    assert error.code == "unsupported_run_profile"
    assert error.detail == "foreign_catalog_profile"
else:
    raise AssertionError("an unsupported profile was accepted")
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
