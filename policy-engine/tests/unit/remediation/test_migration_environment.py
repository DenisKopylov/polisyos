"""Check the preflight at the registered artifact runner boundary."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tools.ops_runners.migrations import environment, migrate

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("missing", ["yaml", "psycopg"])
def test_missing_driver_or_decoder_stops_before_lock_or_artifact_io(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    """An import failure must not silently switch to another converter or backend."""
    from types import SimpleNamespace

    monkeypatch.setattr(
        environment,
        "sys",
        SimpleNamespace(
            prefix=sys.prefix,
            base_prefix="separate-base",
            flags=SimpleNamespace(ignore_environment=True, no_user_site=True),
        ),
    )
    monkeypatch.setitem(sys.modules, missing, None)
    monkeypatch.setattr(
        environment.subprocess, "run", lambda *a, **k: pytest.fail("lock check reached")
    )
    monkeypatch.setattr(migrate, "_load", lambda *a, **k: pytest.fail("artifact opened"))
    with pytest.raises(RuntimeError, match=f"unavailable migration dependency: {missing}"):
        migrate.main(["dataset_manifest", "--check-environment"])


def test_read_only_preflight_rejects_artifact_paths(tmp_path: Path) -> None:
    """Supplying a writable destination cannot turn preflight into conversion."""
    source = tmp_path / "input.json"
    target = tmp_path / "target.json"
    source.write_text("{}")
    target.write_bytes(b"prior")
    with pytest.raises(SystemExit) as result:
        migrate.main(["dataset_manifest", str(source), str(target), "--check-environment"])
    assert result.value.code == 2
    assert target.read_bytes() == b"prior"


def test_migration_commands_point_to_the_locked_installable_extra() -> None:
    """The dependency hint must select the driver and decoder in the same profile."""
    import tomllib

    from tools.registry import TOOL_SPECS_BY_KEY

    project = tomllib.loads((migrate.REPO_ROOT / "pyproject.toml").read_text())
    for name in ("migrate", "migrate-duckdb-to-pg"):
        extras = TOOL_SPECS_BY_KEY[("migrations", name)].required_extras
        assert extras == ("migrations",)
        declared = project["project"]["optional-dependencies"][extras[0]]
        assert {value.split(">=")[0].lower() for value in declared} == {"pyyaml", "psycopg[binary]"}
