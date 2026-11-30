from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tools.devx.workspace import _repo_hygiene, benchmark_surfaces
from tools.devx.workspace._common import CommandSpec


def _spec(label: str, *argv: str) -> CommandSpec:
    return CommandSpec(label=label, argv=argv, cwd=Path("."))


def test_phase8_expand_files_target_only_authored_shell_and_yaml() -> None:
    files = _repo_hygiene.expand_files(
        _repo_hygiene.BENCHMARK_RESEARCH_SCOPE,
        suffixes=(".sh", ".yaml", ".yml"),
    )

    assert "benchmarks/run_all_benchmarks.sh" in files
    assert "tools/research/benchmarks/run_all_benchmarks.sh" in files
    assert "benchmarks/comparators/research_acceptance_environment.yml" in files
    assert all(not file_path.endswith((".json", ".log", ".md")) for file_path in files)


def test_markdownlint_ignores_phase8_benchmark_and_research_markdown() -> None:
    config_text = (_repo_hygiene.PRODUCT_ROOT / ".markdownlint-cli2.jsonc").read_text(
        encoding="utf-8"
    )

    assert '"benchmarks/**/*.md"' in config_text
    assert '"tools/research/**/*.md"' in config_text


def test_benchmark_surfaces_default_sequence(monkeypatch) -> None:
    seen: list[CommandSpec] = []
    python_files = _repo_hygiene.current_python_files(_repo_hygiene.BENCHMARK_RESEARCH_SCOPE)
    assert "benchmarks/build_release_summary.py" in python_files
    assert "tools/research/benchmarks/build_release_summary.py" in python_files
    assert all(path.endswith(".py") for path in python_files)

    monkeypatch.setattr(benchmark_surfaces, "run_command", lambda spec: seen.append(spec))
    monkeypatch.setattr(
        benchmark_surfaces,
        "uv_run",
        lambda label, *argv, cwd=None: _spec(label, *argv),
    )
    monkeypatch.setattr(
        benchmark_surfaces,
        "pre_commit_hook",
        lambda hook_id, *, label, files=None: _spec(label, hook_id, *(files or ())),
    )

    def _fake_expand_files(
        raw_paths: list[str] | tuple[str, ...],
        *,
        suffixes: tuple[str, ...],
        exclude_prefixes: tuple[str, ...] = (),
    ) -> list[str]:
        assert raw_paths == _repo_hygiene.BENCHMARK_RESEARCH_SCOPE
        assert exclude_prefixes == ()
        if suffixes == (".sh",):
            return [
                "benchmarks/run_all_benchmarks.sh",
                "tools/research/benchmarks/run_all_benchmarks.sh",
            ]
        assert suffixes == (".yaml", ".yml")
        return ["benchmarks/comparators/research_acceptance_environment.yml"]

    monkeypatch.setattr(benchmark_surfaces, "expand_files", _fake_expand_files)

    exit_code = benchmark_surfaces.main([])

    assert exit_code == 0
    assert [spec.label for spec in seen] == [
        "ruff check benchmark/research authored Python",
        "ruff format --check benchmark/research authored Python",
        "shfmt benchmark/research shell",
        "shellcheck benchmark/research shell",
        "yamllint benchmark/research YAML",
    ]
    assert seen[0].argv == (
        "ruff",
        "check",
        "--select",
        "E,F,I,UP",
        "--ignore",
        "E402,E501",
        *python_files,
    )
    assert seen[1].argv == ("ruff", "format", "--check", *python_files)


@pytest.mark.parametrize(
    ("relative_root", "benchmark_exit", "block_summary", "expected_exit"),
    [(True, 0, False, 0), (False, 0, False, 0), (True, 37, False, 37), (True, 0, True, 1)],
)
def test_nightly_contour_wrapper_uses_product_root_and_real_summary(
    tmp_path: Path,
    relative_root: bool,
    benchmark_exit: int,
    block_summary: bool,
    expected_exit: int,
) -> None:
    product_root = _repo_hygiene.PRODUCT_ROOT.resolve()
    caller = tmp_path / "unrelated working directory"
    caller.mkdir()
    selected = caller / "selected reports"
    commands = tmp_path / "commands"
    commands.mkdir()
    log = tmp_path / "runner.jsonl"
    uv = commands / "uv"
    uv.write_text(
        """#!/bin/sh
exec "$PYTHON" - "$@" <<'STUB'
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
assert args[:4] == ["run", "polisyos-tools", "benchmarks", "run-all"], args
assert args[args.index("--mode") + 1] == "smoke"
output = Path(args[args.index("--json-dir") + 1])
with Path(os.environ["BENCH_TEST_LOG"]).open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({"cwd": str(Path.cwd()), "output": str(output.resolve())}) + "\\n")
exit_code = int(os.environ["BENCH_TEST_EXIT"])
if exit_code:
    raise SystemExit(exit_code)
assert output.is_absolute(), output
output.mkdir(parents=True, exist_ok=True)
payload = {
    "suite_id": output.name,
    "validation_contour": args[args.index("--contour") + 1] if "--contour" in args else "legacy",
    "visibility": args[args.index("--visibility") + 1] if "--visibility" in args else "public",
    "overall_status": "passed",
}
(output / "suite.json").write_text(json.dumps(payload), encoding="utf-8")
if os.environ["BENCH_TEST_BLOCK_SUMMARY"] == "yes":
    (output / "release_summary.json").mkdir()
STUB
""",
        encoding="utf-8",
    )
    uv.chmod(0o755)
    wrapper = product_root / "tools/quality/validation/run_benchmark_contours.sh"
    completed = subprocess.run(
        ["bash", str(wrapper)],
        cwd=caller,
        env={
            **os.environ,
            "PATH": str(commands) + os.pathsep + os.environ["PATH"],
            "PYTHON": sys.executable,
            "BENCH_MODE": "smoke",
            "BENCH_JSON_ROOT": selected.name if relative_root else str(selected),
            "BENCH_TEST_LOG": str(log),
            "BENCH_TEST_EXIT": str(benchmark_exit),
            "BENCH_TEST_BLOCK_SUMMARY": "yes" if block_summary else "no",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert completed.returncode == expected_exit, completed.stderr

    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    lanes = (
        "legacy_floor",
        "production",
        "academic_public",
        "academic_hidden",
        "academic_shadow",
        "prod_shadow",
    )
    executed = lanes if expected_exit == 0 else lanes[:1]
    assert calls == [
        {"cwd": str(product_root), "output": str(selected / lane)} for lane in executed
    ]

    merged = selected / "release_summary.json"
    if expected_exit:
        assert not merged.exists()
        assert not (selected / lanes[0] / "release_summary.json").is_file()
        if block_summary:
            assert "IsADirectoryError" in completed.stderr
        return

    for lane in lanes:
        report = json.loads((selected / lane / "release_summary.json").read_text(encoding="utf-8"))
        assert report["json_dir"] == str(selected / lane)
        assert report["n_payloads"] == 1
    aggregate = json.loads(merged.read_text(encoding="utf-8"))
    assert aggregate["json_dir"] == str(selected)
    assert aggregate["n_payloads"] == 6
    assert {contour: row["n_suites"] for contour, row in aggregate["contour_matrix"].items()} == {
        "legacy": 1,
        "production": 2,
        "academic": 3,
    }
