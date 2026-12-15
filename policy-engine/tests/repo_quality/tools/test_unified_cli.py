from __future__ import annotations

import ast
import errno
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
import tomllib
from contextlib import contextmanager
from importlib.metadata import distribution
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from defusedxml.ElementTree import fromstring

import tools.cli as unified_cli
import tools.registry as registry_module
from tools.cli import EX_CONFIG, main
from tools.lib.output import ToolMessage, ToolResult, format_tool_result
from tools.lib.runner import ToolSpec, ToolStatus
from tools.lib.timing import ToolRunRecord, append_timing_record, read_timing_records
from tools.ops_runners.runtime_cli import foundry_main
from tools.ops_runners.runtime_cli import main as polisyos_main
from tools.registry import (
    CATEGORY_MANIFEST,
    TOOL_SPECS_BY_KEY,
    dependency_edges,
    render_reference_docs,
    zones,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_polisyos_console_script_uses_tools_composition_root() -> None:
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    installed_entrypoint = next(
        entrypoint
        for entrypoint in distribution("policy-engine").entry_points
        if entrypoint.group == "console_scripts" and entrypoint.name == "polisyos"
    )

    assert project["project"]["scripts"]["polisyos"] == "tools.ops_runners.runtime_cli:main"
    assert installed_entrypoint.value == "tools.ops_runners.runtime_cli:main"
    assert installed_entrypoint.load() is polisyos_main


def test_foundry_console_script_uses_runtime_composition_root() -> None:
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert project["project"]["scripts"]["polisyos-foundry"] == (
        "tools.ops_runners.runtime_cli:foundry_main"
    )


def test_foundry_runtime_composition_injects_scientist_release_consumer(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    from polisyos.scientist.governance import blueprint_release

    build_root = tmp_path / "build"
    manifest_path = build_root / "bundles" / "d5" / "release_manifest.json"
    runtime_bundle_dir = build_root / "runtime_bundle_v1"
    method_contract_bundle_dir = build_root / "method_contract_bundle_v1"
    calls: dict[str, object] = {}

    def _run_release(**kwargs):
        calls.update(kwargs)
        return SimpleNamespace(
            passed=True,
            manifest_path=str(manifest_path),
            release_bundle_root=str(manifest_path.parent),
            governance_verdict="approve",
            release_admissibility_status="admissible",
            packet_ref="packet-123",
            steps=[],
            notes=[],
            model_dump=lambda mode="json": {
                "passed": True,
                "governance_verdict": "approve",
                "release_admissibility_status": "admissible",
                "packet_ref": "packet-123",
            },
        )

    monkeypatch.setattr(blueprint_release, "run_verified_ukraine_d5_release", _run_release)
    rc = foundry_main(
        [
            "release-acceptance",
            "--manifest-path",
            str(manifest_path),
            "--runtime-bundle-dir",
            str(runtime_bundle_dir),
            "--method-contract-bundle-dir",
            str(method_contract_bundle_dir),
            "--store-root",
            str(build_root / "cas"),
            "--json",
        ]
    )

    assert rc == 0
    json_payload = json.loads(capsys.readouterr().out)
    assert json_payload["packet_ref"] == "packet-123"
    assert json_payload["governance_verdict"] == "approve"
    assert json_payload["release_admissibility_status"] == "admissible"
    assert calls == {
        "build_root": build_root.resolve(),
        "release_manifest_path": manifest_path,
        "runtime_bundle_dir": runtime_bundle_dir,
        "method_contract_bundle_dir": method_contract_bundle_dir,
        "cas_root": build_root / "cas",
    }

    text_rc = foundry_main(
        [
            "release-acceptance",
            "--manifest-path",
            str(manifest_path),
            "--runtime-bundle-dir",
            str(runtime_bundle_dir),
            "--method-contract-bundle-dir",
            str(method_contract_bundle_dir),
            "--store-root",
            str(build_root / "cas"),
        ]
    )
    text_output = capsys.readouterr().out
    assert text_rc == 0
    assert "governance_verdict=approve" in text_output
    assert "release_admissibility_status=admissible" in text_output


def _entry_callable(path: Path) -> str | None:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "main":
            return "main"
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "check":
            return "check"
    return None


def test_unified_cli_help_discovers_tool_categories(capsys) -> None:
    exit_code = main(["--help"])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "Commands:" in captured.out
    assert "diagnostics" in captured.out
    assert "workspace" in captured.out


@pytest.mark.parametrize(
    "command",
    [
        ["workspace", "doctor", "--worktree-admission", "resume"],
        ["workspace", "task", "start"],
        ["validation", "check-policy-design-case-layer3-g6-readiness"],
    ],
)
def test_confined_commands_never_append_to_ambient_logs(tmp_path, monkeypatch, command) -> None:
    log = tmp_path / "protected.jsonl"
    log.write_bytes(b"original\n")
    monkeypatch.setenv("POLISYOS_TOOLS_TIMING_LOG", str(log))
    for args, status in ((["--help"], 0), (["--timing-log", str(log), "--help"], 2)):
        assert main([*command, *args]) == status
        assert log.read_bytes() == b"original\n"
    assert main([*command, "--unknown-option"]) != 0
    assert log.read_bytes() == b"original\n"


def test_registered_tool_interrupt_preserves_exit_state_and_normal_control(
    monkeypatch,
) -> None:
    spec = ToolSpec(
        name="interrupt-probe",
        zone="test",
        category="test",
        module="tests.fixture",
    )
    timing_state: dict[str, object] = {}

    @contextmanager
    def capture_timing(_spec):
        yield timing_state

    def run_tool() -> int:
        return unified_cli._run_registered_tool(
            spec,
            (),
            output_format="text",
            skip_preflight=True,
            allow_degraded=False,
            allow_deprecated=False,
            timing_log=None,
        )

    monkeypatch.setattr(unified_cli, "timed_tool_run", capture_timing)
    monkeypatch.setattr(unified_cli, "_append_timing_record", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(unified_cli, "invoke_tool_main", lambda *_: 0)
    assert run_tool() == 0
    assert timing_state["status"] == "ok"
    assert timing_state["exit_code"] == 0

    timing_state.clear()

    def interrupt(*_args):
        raise KeyboardInterrupt("test cancellation")

    monkeypatch.setattr(unified_cli, "invoke_tool_main", interrupt)
    assert run_tool() == 130
    assert timing_state["status"] == "interrupted"
    assert timing_state["exit_code"] == 130


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires a POSIX named pipe")
@pytest.mark.parametrize("output_format", ["text", "json", "junit"])
def test_registered_cli_sigint_preserves_operator_receipt(
    tmp_path: Path, output_format: str
) -> None:
    policy = tmp_path / "waiting-policy.toml"
    os.mkfifo(policy)
    timing_log = tmp_path / "timing.jsonl"
    receipt = tmp_path / f"interrupted.{output_format}"
    command = [
        sys.executable,
        "-B",
        "-m",
        "tools.cli",
        "lint",
        "lint-imports",
        "--output-format",
        output_format,
        "--timing-log",
        str(timing_log),
        "--policy",
        str(policy),
    ]

    with (
        receipt.open("w", encoding="utf-8") as captured,
        subprocess.Popen(  # noqa: S603 - trusted repository CLI with disposable input.
            command,
            cwd=REPO_ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=captured,
            encoding="utf-8",
        ) as process,
    ):
        try:
            # A writer can connect only after the registered command reaches the policy read.
            deadline = time.monotonic() + 15
            while True:
                try:
                    writer = os.open(policy, os.O_WRONLY | os.O_NONBLOCK)
                except OSError as exc:
                    if exc.errno != errno.ENXIO:
                        raise
                    assert process.poll() is None, receipt.read_text(encoding="utf-8")
                    assert time.monotonic() < deadline, "tool did not open its policy"
                    time.sleep(0.02)
                else:
                    break

            try:
                process.send_signal(signal.SIGINT)
                stdout, _ = process.communicate(timeout=10)
            finally:
                os.close(writer)
        finally:
            if process.poll() is None:
                process.kill()

    outcome = receipt.read_text(encoding="utf-8")
    assert process.returncode == 130, outcome
    assert stdout == ""
    if output_format == "json":
        report = json.loads(outcome)
        assert report["tool"] == "lint.lint-imports"
        assert report["status"] == "interrupted"
        assert report["exit_code"] == 130
        summary = report["summary"]
    elif output_format == "junit":
        junit = fromstring(outcome)
        assert junit.attrib["name"] == "lint.lint-imports"
        assert junit.attrib["tests"] == junit.attrib["failures"] == "1"
        assert junit.attrib["skipped"] == "0"
        (failure,) = junit.findall("./testcase/failure")
        assert failure.attrib["type"] == "interrupted"
        summary = failure.attrib["message"]
        assert failure.text == summary
    else:
        header, summary = outcome.splitlines()
        assert header == "lint.lint-imports: interrupted"

    assert "Check for partial output and recorded effects before retrying." in summary
    (record,) = read_timing_records(timing_log)
    assert record.tool == "lint.lint-imports"
    assert record.status == "interrupted"
    assert record.exit_code == 130
    assert record.output_format == output_format


def test_registry_discovers_zoned_package_entry_points() -> None:
    missing: list[str] = []
    for category, manifest in CATEGORY_MANIFEST.items():
        for path in sorted(manifest.implementation_root.glob("*.py")):
            if path.name in {"__init__.py", "_common.py"}:
                continue
            if _entry_callable(path) is None:
                continue
            command = path.stem.replace("_", "-")
            if (category, command) not in TOOL_SPECS_BY_KEY:
                missing.append(f"{category}.{command}")

    assert missing == []


def test_list_groups_commands_by_zone(capsys) -> None:
    exit_code = main(["list"])

    captured = capsys.readouterr()
    assert exit_code == 0
    for zone in zones():
        assert f"{zone}:" in captured.out
    assert "  workspace:" in captured.out
    assert "  benchmarks:" in captured.out


def test_quarantined_tools_block_before_import(capsys) -> None:
    exit_code = main(["diagnostics", "check-udf-perf"])

    captured = capsys.readouterr()
    assert exit_code == EX_CONFIG
    assert "quarantined" in captured.err
    assert "polisyos.fabric.udf.engine" in captured.err


def test_command_help_delegates_to_underlying_parser(capsys) -> None:
    exit_code = main(["diagnostics", "check-setup", "--help"])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "Smoke test" in captured.out


def test_graph_and_reference_docs_are_generated_from_metadata(capsys) -> None:
    graph_exit = main(["graph", "--format", "mermaid"])
    graph_output = capsys.readouterr().out

    assert graph_exit == 0
    assert graph_output.startswith("graph TD")
    assert ("diagnostics.gen-schema", "diagnostics.abi-diff") in dependency_edges()
    docs = render_reference_docs()
    assert "## Zones" in docs
    assert "## Dependency Graph" in docs
    assert "`check-udf-perf` | `quarantined`" in docs
    assert "`polisyos-tools workspace bootstrap`" in docs
    assert "`polisyos-tools workspace lint-fast`" in docs
    assert "`polisyos-tools workspace format-check`" in docs


def test_docs_command_is_repo_root_independent_and_check_rejects_field_drift(
    tmp_path: Path,
    monkeypatch,
) -> None:
    runner = CliRunner()
    generated: list[bytes] = []
    roots = (
        tmp_path / "checkout-a" / "policy-engine",
        tmp_path / "checkout-b" / "policy-engine",
    )

    for root in roots:
        (root / "src").mkdir(parents=True)
        (root / "tools").mkdir()
        (root / "pyproject.toml").write_text("[project]\nname = 'fixture'\n", encoding="utf-8")
        output = root / "docs" / "reference" / "tools.md"
        output.parent.mkdir(parents=True)
        monkeypatch.setattr(registry_module, "__file__", str(root / "tools" / "registry.py"))

        write_result = runner.invoke(unified_cli.cli, ["docs", "--output", str(output)])
        assert write_result.exit_code == 0, write_result.output
        check_result = runner.invoke(
            unified_cli.cli,
            ["docs", "--check", "--output", str(output)],
        )
        assert check_result.exit_code == 0, check_result.output
        generated.append(output.read_bytes())

    output_a, output_b = generated
    sha_a = hashlib.sha256(output_a).hexdigest()
    sha_b = hashlib.sha256(output_b).hexdigest()
    assert output_a == output_b, f"root-dependent docs: sha256 {sha_a} != {sha_b}"

    corrupted_output = roots[1] / "docs" / "reference" / "tools.md"
    corrupted = output_b.replace(
        b"| `diagnostics` | `check-udf-perf` | `quarantined` |",
        b"| `diagnostics` | `check-udf-perf` | `active` |",
        1,
    )
    assert corrupted != output_b
    corrupted_output.write_bytes(corrupted)
    monkeypatch.setattr(registry_module, "__file__", str(roots[1] / "tools" / "registry.py"))
    drift_result = runner.invoke(
        unified_cli.cli,
        ["docs", "--check", "--output", str(corrupted_output)],
    )
    assert drift_result.exit_code != 0
    assert "Generated docs drift detected" in drift_result.output
    corrupted_output.write_bytes(output_b)


def test_completion_snippets_cover_supported_shells(capsys) -> None:
    assert main(["completion", "zsh"]) == 0
    assert "_POLISYOS_TOOLS_COMPLETE=zsh_source" in capsys.readouterr().out


def test_common_output_formatters_are_structured() -> None:
    result = ToolResult(
        tool="lint.example",
        status="failed",
        exit_code=1,
        messages=(
            ToolMessage(
                level="error",
                message="bad thing",
                path="x.py",
                line=3,
                rule_id="T1",
            ),
        ),
    )

    assert format_tool_result(result, "json").endswith("\n")
    assert '"status": "failed"' in format_tool_result(result, "json")
    assert '"version": "2.1.0"' in format_tool_result(result, "sarif")
    junit = fromstring(format_tool_result(result, "junit"))
    assert junit.attrib["tests"] == junit.attrib["failures"] == "1"
    assert [item.get("message") for item in junit.findall("./testcase/failure")] == ["bad thing"]


def test_output_formatters_load_elementtree_only_for_junit() -> None:
    script = r"""
import json
import sys

sys.path.insert(0, sys.argv[1])
module_name = "xml.etree.ElementTree"
xml_imports = []

def observe_import(event, arguments):
    if event == "import" and arguments[0] == module_name:
        xml_imports.append(event)

assert module_name not in sys.modules
sys.addaudithook(observe_import)
from tools.lib.output import ToolResult, format_tool_result
assert not xml_imports, "ElementTree was requested while loading the output module"

result = ToolResult.failed("lint.example", "unexpected <value> & input")
assert format_tool_result(result, "text").startswith("lint.example: failed\n")
assert json.loads(format_tool_result(result, "json"))["status"] == "failed"
assert not xml_imports, "ElementTree was requested for text or JSON"
assert module_name not in sys.modules

junit = format_tool_result(result, "junit")
assert xml_imports and module_name in sys.modules
sys.stdout.write(junit)
"""
    completed = subprocess.run(  # noqa: S603 - trusted repo-local output check
        [sys.executable, "-I", "-S", "-B", "-c", script, str(REPO_ROOT)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    junit = fromstring(completed.stdout)
    assert junit.attrib["tests"] == junit.attrib["failures"] == "1"
    (failure,) = junit.findall("./testcase/failure")
    assert failure.text == failure.get("message") == "unexpected <value> & input"


def test_registered_tool_summary_failure_reaches_junit(tmp_path: Path, capsys) -> None:
    policy = tmp_path / "invalid.toml"
    policy.write_text("policy = [", encoding="utf-8")
    args = ["lint", "lint-imports", "--policy", str(policy), "--output", str(tmp_path)]

    assert main([*args, "--output-format", "json"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    report = json.loads(captured.err)
    assert report["tool"] == "lint.lint-imports"
    assert report["status"] == "failed"
    assert report["exit_code"] == 1
    assert report["messages"] == []
    assert "IsADirectoryError" in report["summary"]

    assert main([*args, "--output-format", "junit"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    junit = fromstring(captured.err)
    assert junit.attrib["tests"] == junit.attrib["failures"] == "1"
    assert junit.attrib["skipped"] == "0"
    (failure,) = junit.findall("./testcase/failure")
    assert "IsADirectoryError" in failure.get("message", "")
    assert failure.text == failure.get("message")


@pytest.mark.parametrize(
    ("status", "messages", "test_count", "failure_count", "skip_count"),
    [
        ("ok", (), 1, 0, 0),
        ("failed", (ToolMessage("warning", "partial output"),), 2, 1, 0),
        ("skipped", (), 1, 0, 1),
        ("skipped", (ToolMessage("warning", "partial output"),), 2, 0, 1),
    ],
)
def test_junit_summary_outcome_preserves_message_cases(
    status: str,
    messages: tuple[ToolMessage, ...],
    test_count: int,
    failure_count: int,
    skip_count: int,
) -> None:
    result = ToolResult(tool="example", status=status, summary="summary", messages=messages)

    junit = fromstring(format_tool_result(result, "junit"))

    assert len(junit.findall("./testcase")) == int(junit.attrib["tests"]) == test_count
    failures = junit.findall("./testcase/failure")
    skipped = junit.findall("./testcase/skipped")
    assert len(failures) == int(junit.attrib["failures"]) == failure_count
    assert len(skipped) == int(junit.attrib["skipped"]) == skip_count
    for item in (*failures, *skipped):
        assert item.text == item.get("message") == "summary"


def test_legacy_statuses_are_explicit() -> None:
    assert TOOL_SPECS_BY_KEY[("diagnostics", "check-udf-perf")].status == ToolStatus.QUARANTINED
    assert TOOL_SPECS_BY_KEY[("demos", "run-export-demo")].status == ToolStatus.DEPRECATED


def test_report_timing_summarizes_budgeted_runs(tmp_path: Path, capsys) -> None:
    timing_log = tmp_path / "timing.jsonl"
    append_timing_record(
        timing_log,
        ToolRunRecord(
            tool="workspace.verify",
            category="workspace",
            output_format="text",
            status="ok",
            preflight_status="ok",
            started_at="2026-04-13T10:00:00+00:00",
            duration_ms=450000.0,
            exit_code=0,
            mode="check",
        ),
    )
    append_timing_record(
        timing_log,
        ToolRunRecord(
            tool="lint.lint-imports",
            category="lint",
            output_format="json",
            status="failed",
            preflight_status="ok",
            started_at="2026-04-13T10:01:00+00:00",
            duration_ms=1200.0,
            exit_code=1,
        ),
    )

    summary_path = tmp_path / "timing-summary.md"
    exit_code = main(
        [
            "report-timing",
            "--timing-log",
            str(timing_log),
            "--output-format",
            "json",
            "--limit",
            "2",
            "--summary-markdown",
            str(summary_path),
        ]
    )

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert exit_code == 0
    assert payload["record_count"] == 2
    assert payload["summaries"][0]["tool"] == "workspace.verify"
    assert payload["summaries"][0]["latest_mode"] == "check"
    assert payload["summaries"][0]["over_budget_runs"] == 1
    assert summary_path.exists()
    assert "Tool Timing Summary" in summary_path.read_text(encoding="utf-8")


def test_report_timing_lists_measured_catalog_lanes_without_a_timing_log(
    tmp_path: Path, capsys
) -> None:
    """Catch a report surface that hides a measured lane before local execution."""

    missing_log = tmp_path / "missing.jsonl"

    exit_code = main(
        [
            "report-timing",
            "--timing-log",
            str(missing_log),
            "--output-format",
            "json",
            "--include-unmeasured",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["record_count"] == 0
    assert payload["timing_budget_catalog_scope"] == "committed_rows_plus_log_derived_lanes"
    # With no recorded log there is nothing to derive, so no lane can be reported unbudgeted.
    # The field is a list of observed-but-absent lanes now, not a constant excuse string.
    assert payload["uncatalogued_lanes"] == []
    frontend_lint = next(
        lane
        for lane in payload["lane_summaries"]
        if lane["timing_key"] == "frontend.eslint:default"
    )
    assert frontend_lint["state"] == "measured"
    assert frontend_lint["local_runs"] == 0


def test_report_timing_text_lists_catalog_lanes_without_a_timing_log(
    tmp_path: Path, capsys
) -> None:
    """Catch text rendering that returns before printing its before-run catalog projection."""

    exit_code = main(
        [
            "report-timing",
            "--timing-log",
            str(tmp_path / "missing.jsonl"),
            "--include-unmeasured",
        ]
    )

    output = capsys.readouterr().out
    assert exit_code == 0
    assert "Budget lanes" in output
    assert "frontend.eslint:default: state=measured" in output
    # The committed rows rest on at most 4 samples, so none may be presented as a p95.
    assert "basis=max_observed" in output
    assert "too few for a p95" in output


def test_quarantined_preflight_records_skipped_run(tmp_path: Path, capsys) -> None:
    timing_log = tmp_path / "timing.jsonl"

    exit_code = main(["diagnostics", "check-udf-perf", "--timing-log", str(timing_log)])

    captured = capsys.readouterr()
    records = read_timing_records(timing_log)
    assert exit_code == EX_CONFIG
    assert "quarantined" in captured.err
    assert records[-1].tool == "diagnostics.check-udf-perf"
    assert records[-1].status == "skipped"
    assert records[-1].preflight_status == "quarantined"


def test_python_module_cli_smoke_subprocess() -> None:
    result = subprocess.run(  # noqa: S603 - trusted repo-local CLI smoke test
        # Trusted smoke invocation of the repo-local CLI.
        [sys.executable, "-m", "tools.cli", "list", "--output-format", "json"],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert any(item["qualified_name"] == "diagnostics.gen-schema" for item in payload)
    assert any(
        item["zone"] == "research" and item["qualified_name"] == "benchmarks.run-all"
        for item in payload
    )


def test_python_module_compatibility_shim_smoke_subprocess() -> None:
    result = subprocess.run(  # noqa: S603 - trusted compatibility shim smoke test
        # Trusted smoke invocation of the compatibility shim.
        [sys.executable, "-m", "tools.devx.workspace.bootstrap", "--help"],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert "--profile" in result.stdout
