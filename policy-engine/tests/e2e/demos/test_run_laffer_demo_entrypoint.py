from __future__ import annotations

import runpy
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


def test_manual_wrapper_launches_canonical_demo_from_outside_product(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    wrapper = Path(__file__).with_name("run_laffer_demo.py")
    namespace = runpy.run_path(str(wrapper), run_name="laffer_wrapper")
    calls: list[tuple[list[str], Path, bool]] = []

    def fake_run(command: list[str], *, cwd: Path, check: bool) -> Any:
        calls.append((command, cwd, check))
        return SimpleNamespace(returncode=17)

    monkeypatch.setattr(namespace["subprocess"], "run", fake_run)
    monkeypatch.chdir(tmp_path)

    assert namespace["main"]() == 17

    repo_root = Path(__file__).resolve().parents[3]
    script = repo_root / "tools" / "research" / "demos" / "run_laffer_demo.py"
    assert calls == [([subprocess.sys.executable, str(script)], repo_root, False)]
