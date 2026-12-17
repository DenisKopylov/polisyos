"""The obsolete Common manifest import alias is absent."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
PRODUCT_ROOT = Path(__file__).resolve().parents[4]


def test_common_manifest_import_alias_is_removed() -> None:
    """The former Common module cannot shadow Fabric's offline migration owner."""
    code = """
import importlib
import importlib.util
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / "src"))
name = "polisyos.common.migrations.manifest"
assert importlib.util.find_spec(name) is None
try:
    importlib.import_module(name)
except ModuleNotFoundError as exc:
    assert exc.name == name
else:
    raise AssertionError("obsolete Common manifest alias remains importable")
import polisyos.common.migrations as common
import polisyos.common.migrations.base as common_base
assert not hasattr(common, "MANIFEST_CURRENT_VERSION")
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
