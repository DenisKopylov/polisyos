"""Measure a locked, isolated interpreter before offline generation writes."""

from __future__ import annotations

import hashlib
import os
import platform
import subprocess
import sys
from importlib import import_module, metadata
from pathlib import Path

from packaging.utils import canonicalize_name

from polisyos.core.contracts.migration import MigrationEnvironment


def _sha256(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _verify_dependencies() -> None:
    """Require the actual callable ABI, even when package metadata is present."""
    for module, attribute in (
        ("yaml", "safe_load"),
        ("duckdb", "connect"),
        ("psycopg", "connect"),
        ("psycopg", "Cursor.executemany"),
        ("polisyos.core.artifacts", "FileSystemCAS.put_json"),
        ("polisyos.core.artifacts", "read_core_json_artifact"),
    ):
        try:
            target: object = import_module(module)
            for part in attribute.split("."):
                target = getattr(target, part)
        except (ImportError, AttributeError, OSError) as exc:
            raise RuntimeError(f"unavailable migration dependency: {module}.{attribute}") from exc
        if not callable(target):
            raise RuntimeError(f"invalid migration dependency: {module}.{attribute}")


def inspect_migration_environment(root: Path) -> MigrationEnvironment:
    """Check the installed migrations extra against uv and report the running interpreter.

    This is a read-only preflight for a checkout with an external virtual
    environment. It never resolves an alternative lock or installs packages.
    Run the worker with isolated Python and a separately enforced network policy.
    """
    root = root.resolve(strict=True)
    prefix = Path(sys.prefix).resolve(strict=True)
    if sys.prefix == sys.base_prefix or not (
        sys.flags.ignore_environment and sys.flags.no_user_site
    ):
        raise RuntimeError("migration requires an isolated virtual environment")
    project, lock = root / "pyproject.toml", root / "uv.lock"
    before = (_sha256(project), _sha256(lock))
    _verify_dependencies()
    check = subprocess.run(
        [
            "uv",
            "sync",
            "--offline",
            "--locked",
            "--check",
            "--no-default-groups",
            "--no-install-project",
            "--extra",
            "migrations",
            "--python",
            sys.executable,
        ],
        cwd=root,
        env={
            **os.environ,
            "UV_OFFLINE": "1",
            "UV_PROJECT_ENVIRONMENT": str(prefix),
            "UV_NO_SYNC": "0",
            "UV_PYTHON_DOWNLOADS": "never",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    if check.returncode:
        raise RuntimeError(f"migration environment differs from the lock: {check.stderr.strip()}")
    components = []
    for dist in metadata.distributions():
        if not Path(dist.locate_file("")).resolve().is_relative_to(prefix):
            raise RuntimeError(f"migration distribution outside environment: {dist.name}")
        components.append(f"{canonicalize_name(dist.name)}=={dist.version}")
    if before != (_sha256(project), _sha256(lock)):
        raise RuntimeError("migration dependency inputs changed during preflight")
    return MigrationEnvironment(
        profile="migrations",
        project_sha256=before[0],
        python=platform.python_version(),
        platform=platform.platform(),
        deps_lock_hash=before[1],
        components=tuple(sorted(components)),
    )
