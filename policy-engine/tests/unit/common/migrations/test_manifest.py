"""The legacy Common manifest module preserves only its version constant."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
PRODUCT_ROOT = Path(__file__).resolve().parents[4]


def test_common_manifest_compatibility_import_has_no_converter_or_registration() -> None:
    """A legacy import cannot create or expose a parallel Common-owned route."""
    code = """
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / "src"))
import polisyos.common.migrations.manifest as legacy
import polisyos.common.migrations.base as common_base
assert legacy.MANIFEST_CURRENT_VERSION == "1.0"
assert not hasattr(legacy, "migrate_manifest_0_9_to_1_0")
assert "dataset_manifest" not in common_base._MIGRATIONS
assert not any(name.startswith("polisyos.fabric") for name in sys.modules)
"""
    completed = subprocess.run(
        [sys.executable, "-IB", "-c", code],
        cwd=PRODUCT_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
