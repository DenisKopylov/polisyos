from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.research.benchmarks import run_all


def _capture_runner(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], Path, bool]]:
    calls: list[tuple[list[str], Path, bool]] = []

    def fake_run_command(
        command: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        check: bool,
    ) -> SimpleNamespace:
        calls.append((command, cwd, check))
        return SimpleNamespace(returncode=23)

    monkeypatch.setattr(run_all, "run_command", fake_run_command)
    return calls


def test_direct_invocation_forwards_sys_argv_to_shell_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = ["--profile", "air-m2", "--mode", "smoke", "--json-dir", "/tmp/reports"]
    monkeypatch.setattr(run_all.sys, "argv", ["run_all.py", *args])
    calls = _capture_runner(monkeypatch)

    assert run_all.main() == 23

    script = Path(run_all.__file__).resolve().with_name("run_all_benchmarks.sh")
    assert calls == [
        (["bash", str(script), *args], run_all.repo_root_from(run_all.__file__), False)
    ]


def test_direct_help_does_not_start_benchmark_runner(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(run_all.sys, "argv", ["run_all.py", "--help"])
    calls = _capture_runner(monkeypatch)

    assert run_all.main() == 0

    assert calls == []
    assert "Usage: polisyos-tools benchmarks run-all" in capsys.readouterr().out


def test_explicit_empty_argv_does_not_fall_back_to_sys_argv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(run_all.sys, "argv", ["run_all.py", "--help"])
    calls = _capture_runner(monkeypatch)

    assert run_all.main([]) == 23

    script = Path(run_all.__file__).resolve().with_name("run_all_benchmarks.sh")
    assert calls == [(["bash", str(script)], run_all.repo_root_from(run_all.__file__), False)]
