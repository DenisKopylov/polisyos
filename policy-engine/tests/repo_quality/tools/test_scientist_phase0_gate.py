from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from defusedxml.ElementTree import fromstring

from tools.ci import check_scientist_phase0_gate
from tools.lib.timing import read_timing_records


def _write_junit_xml(path: Path, names: list[str]) -> None:
    testcases = "\n".join(
        f'    <testcase classname="scientist.phase0" name="{name}" />' for name in names
    )
    path.write_text(
        f'<testsuite name="scientist-phase0">\n{testcases}\n</testsuite>\n',
        encoding="utf-8",
    )


def test_scientist_phase0_gate_builds_passing_json_report(tmp_path: Path) -> None:
    junit_xml = tmp_path / "phase0.xml"
    output_json = tmp_path / "phase0-gate.json"
    _write_junit_xml(
        junit_xml,
        [
            "test_timeout_worker_does_not_swallow_system_exit",
            "test_worker_runtime_error_surfaces_on_future",
            "test_measure_acquire_does_not_swallow_assertion_errors",
            "test_detect_stale_runtime_probe_error_returns_false",
            "test_detect_stale_returns_false_on_runtime_probe_error",
            "test_retry_after_header_and_idempotency_key_are_reused",
            "test_idempotency_key_is_added_even_without_retry_budget",
            "test_compute_idempotency_key_stable_for_same_inputs",
            "test_compute_idempotency_key_changes_on_artifact_change",
            "test_post_record_falls_back_to_reserved_cost_when_accounting_breaks",
            "test_parallel_calls_do_not_overspend_reserved_budget",
            "test_releases_reservation_when_generate_raises",
            "test_releases_reservation_when_task_is_cancelled",
            "test_actual_cost_commit_reconciles_estimate_delta",
            "test_masking_raises_when_target_metric_is_missing",
            "test_masking_raises_when_intervention_step_exceeds_metric_horizon",
            "test_rejects_control_characters_in_env_values",
            "test_sets_and_restores_sanitized_env_values",
            "test_rmse_ci_bootstraps_rmse_directly",
            "test_equal_propensity",
            "test_iid_data",
            "test_spearman_uses_average_ranks_for_ties",
        ],
    )

    exit_code = check_scientist_phase0_gate.main(
        [
            "--junit-xml",
            str(junit_xml),
            "--output",
            str(output_json),
            "--output-format",
            "json",
            "--require-passing",
        ]
    )

    payload = json.loads(output_json.read_text(encoding="utf-8"))

    assert exit_code == 0
    assert payload["assessment_id"] == "scientist_phase0_gate"
    assert payload["passes_all"] is True
    assert payload["category_results"]["async_lifecycle"] is True
    assert payload["category_results"]["statistical_hotfixes"] is True


def test_scientist_phase0_gate_fails_when_required_evidence_is_missing(tmp_path: Path) -> None:
    junit_xml = tmp_path / "phase0.xml"
    output_json = tmp_path / "phase0-gate.json"
    _write_junit_xml(
        junit_xml,
        [
            "test_timeout_worker_does_not_swallow_system_exit",
            "test_retry_after_header_and_idempotency_key_are_reused",
        ],
    )

    exit_code = check_scientist_phase0_gate.main(
        [
            "--junit-xml",
            str(junit_xml),
            "--output",
            str(output_json),
            "--output-format",
            "json",
            "--require-passing",
        ]
    )

    payload = json.loads(output_json.read_text(encoding="utf-8"))

    assert exit_code == 1
    assert payload["passes_all"] is False
    assert "async_lifecycle:test_worker_runtime_error_surfaces_on_future" in payload["notes"]
    assert "statistical_hotfixes:test_spearman_uses_average_ranks_for_ties" in payload["notes"]


@pytest.mark.parametrize("output_format", ["text", "json", "junit"])
def test_scientist_phase0_gate_preserves_partial_progress_and_recovery(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], output_format: str
) -> None:
    junit_xml = tmp_path / "masking.xml"
    report = tmp_path / "gate-report"
    _write_junit_xml(
        junit_xml,
        [
            "test_masking_raises_when_target_metric_is_missing",
            "test_masking_raises_when_intervention_step_exceeds_metric_horizon",
        ],
    )
    args = [
        "--junit-xml",
        str(junit_xml),
        "--output-format",
        output_format,
        "--output",
        str(report),
    ]
    assert check_scientist_phase0_gate.main([*args, "--require-passing"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    operator_summary = captured.err.strip()
    assert "2/22 required cases reported passing" in operator_summary
    assert "Run the listed cases" in operator_summary
    assert "Use --junit-xml once per report." in operator_summary

    rendered = report.read_text(encoding="utf-8")
    if output_format == "json":
        payload = json.loads(rendered)
        assert payload["operator_summary"] == operator_summary
        assert payload["category_results"]["masking_fail_closed"] is True
        assert len(payload["notes"]) == 20
    elif output_format == "junit":
        suite = fromstring(rendered)
        assert suite.get("failures") == "20"
        assert len(suite.findall("./testcase/failure")) == 20
        assert suite.findtext("system-out") == operator_summary
    else:
        assert rendered.splitlines()[1] == operator_summary

    assert check_scientist_phase0_gate.main(args) == 0
    assert capsys.readouterr().err.strip() == operator_summary


def test_scientist_phase0_gate_distinguishes_invalid_junit_from_missing_evidence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    junit_xml = tmp_path / "invalid.xml"
    junit_xml.write_text("<testsuite><testcase", encoding="utf-8")

    assert (
        check_scientist_phase0_gate.main(
            ["--junit-xml", str(junit_xml), "--output-format", "json", "--require-passing"]
        )
        == 2
    )

    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert "invalid JUnit XML" in payload["error"]
    assert "Regenerate the indicated JUnit report" in payload["operator_summary"]
    assert "reported passing" not in payload["operator_summary"]


def _read_phase0_cli_outcome(
    input_path: Path, evidence_dir: Path, *, repo_root: Path
) -> tuple[int, str, dict[str, object], int]:
    evidence_dir.mkdir()
    exit_codes = {}
    for output_format in ("json", "junit"):
        stdout_path = evidence_dir / f"{output_format}.stdout"
        stderr_path = evidence_dir / f"{output_format}.stderr"
        report = evidence_dir / f"report.{output_format}"
        command = [
            sys.executable,
            "-B",
            "-m",
            "tools.cli",
            "ci",
            "check-scientist-phase0-gate",
            "--output-format",
            output_format,
            "--timing-log",
            str(evidence_dir / f"{output_format}.timing.jsonl"),
            "--",
            "--junit-xml",
            str(input_path),
            "--output",
            str(report),
            "--output-format",
            output_format,
            "--require-passing",
        ]
        with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
            completed = subprocess.run(  # noqa: S603 - run the checked-in CLI.
                command,
                cwd=repo_root,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                check=False,
                timeout=30,
            )
        exit_codes[output_format] = completed.returncode
        (evidence_dir / f"{output_format}.exit").write_text(
            f"{completed.returncode}\n", encoding="utf-8"
        )

    payload = json.loads((evidence_dir / "report.json").read_bytes())
    suite = fromstring((evidence_dir / "report.junit").read_bytes())
    summary = payload["operator_summary"]
    assert isinstance(summary, str) and summary
    assert exit_codes["json"] == exit_codes["junit"]
    for output_format in ("json", "junit"):
        assert (evidence_dir / f"{output_format}.stdout").read_bytes() == b""
        assert (evidence_dir / f"{output_format}.stderr").read_text(
            encoding="utf-8"
        ).strip() == summary
        (record,) = read_timing_records(evidence_dir / f"{output_format}.timing.jsonl")
        assert (record.tool, record.exit_code, record.output_format) == (
            "ci.check-scientist-phase0-gate",
            exit_codes[output_format],
            output_format,
        )
    assert suite.attrib["name"] == "ci.check-scientist-phase0-gate"
    assert suite.findtext("system-out") == summary
    failures = len(suite.findall("./testcase/failure"))
    assert int(suite.attrib["failures"]) == failures
    return exit_codes["json"], summary, payload, failures


def _retain_interrupt_cli_outputs(scratch: Path, evidence_dir: Path) -> None:
    evidence_dir.mkdir()
    for case in sorted(scratch.glob("test_registered_cli_sigint_*")):
        if case.is_symlink() or not case.is_dir():
            continue
        for output_format in ("text", "json", "junit"):
            report = case / f"interrupted.{output_format}"
            if report.is_file():
                shutil.copyfile(report, evidence_dir / report.name)
                timing = case / "timing.jsonl"
                if timing.is_file():
                    shutil.copyfile(timing, evidence_dir / f"{output_format}.timing.jsonl")


def _read_interrupt_cli_outcome(evidence_dir: Path) -> tuple[int, str]:
    payload = json.loads((evidence_dir / "interrupted.json").read_bytes())
    assert payload["tool"] == "lint.lint-imports"
    assert payload["status"] == "interrupted"
    exit_code = payload["exit_code"]
    assert exit_code == 130
    summary = payload["summary"]
    assert (evidence_dir / "interrupted.text").read_text(encoding="utf-8").splitlines() == [
        "lint.lint-imports: interrupted",
        summary,
    ]
    suite = fromstring((evidence_dir / "interrupted.junit").read_bytes())
    assert suite.attrib["name"] == payload["tool"]
    (failure,) = suite.findall("./testcase/failure")
    assert suite.attrib["failures"] == "1"
    assert failure.attrib["type"] == "interrupted"
    assert failure.get("message") == failure.text == summary
    for output_format in ("text", "json", "junit"):
        (record,) = read_timing_records(evidence_dir / f"{output_format}.timing.jsonl")
        assert (record.tool, record.status, record.exit_code, record.output_format) == (
            payload["tool"],
            payload["status"],
            exit_code,
            output_format,
        )
    assert "Check for partial output and recorded effects before retrying." in summary
    return exit_code, summary


def test_hosted_phase0_operator_evidence() -> None:
    """Read actual child statuses and reports before preparing a hosted operator summary."""
    evidence_path = os.environ.get("POLISYOS_UX27_EVIDENCE_DIR")
    if not evidence_path:
        pytest.skip("requires the Phase 0 job's full, partial and interrupted inputs")
    evidence_dir = Path(evidence_path).resolve()
    repo_root = Path(__file__).resolve().parents[3]
    git = shutil.which("git")
    assert git is not None
    commit = subprocess.check_output(  # noqa: S603 - bind evidence to the local checkout.
        [git, "rev-parse", "HEAD"], cwd=repo_root, text=True
    ).strip()
    (evidence_dir / "checkout-sha.txt").write_text(f"{commit}\n", encoding="utf-8")
    assert commit == os.environ.get("GITHUB_SHA", commit)

    interrupt_dir = evidence_dir / "interrupted"
    _retain_interrupt_cli_outputs(Path(os.environ["POLISYOS_UX27_INTERRUPT_DIR"]), interrupt_dir)
    refused_input = evidence_dir / "refused-input.xml"
    refused_input.write_text("<testsuite><testcase", encoding="utf-8")
    inputs = {
        "complete": evidence_dir.parent / "scientist-phase0.xml",
        "refused": refused_input,
        "partial": evidence_dir / "partial-input.xml",
    }
    complete, refused, partial = (
        _read_phase0_cli_outcome(input_path, evidence_dir / label, repo_root=repo_root)
        for label, input_path in inputs.items()
    )

    complete_exit, complete_summary, complete_payload, complete_failures = complete
    assert complete_exit == complete_failures == 0
    assert complete_payload["passes_all"] is True
    assert "22/22 required cases reported passing" in complete_summary

    refused_exit, refused_summary, refused_payload, refused_failures = refused
    assert refused_exit == 2 and refused_failures == 1
    assert "invalid JUnit XML" in str(refused_payload["error"])
    assert "Regenerate the indicated JUnit report" in refused_summary

    partial_exit, partial_summary, partial_payload, partial_failures = partial
    assert partial_exit == 1 and partial_failures == 20
    assert partial_payload["passes_all"] is False
    notes = partial_payload["notes"]
    assert isinstance(notes, list) and len(notes) == partial_failures
    assert "2/22 required cases reported passing" in partial_summary
    assert "Run the listed cases" in partial_summary
    assert "Use --junit-xml once per report." in partial_summary

    interrupt_exit, interrupt_summary = _read_interrupt_cli_outcome(interrupt_dir)
    assert int(os.environ["POLISYOS_UX27_PARTIAL_PYTEST_EXIT"]) == 0
    assert int(os.environ["POLISYOS_UX27_INTERRUPT_PYTEST_EXIT"]) == 0

    rows = (
        ("Complete", complete_exit, complete_summary, "complete"),
        ("Refused", refused_exit, refused_summary, "refused"),
        ("Partial", partial_exit, partial_summary, "partial"),
        ("Interrupted", interrupt_exit, interrupt_summary, "interrupted"),
    )
    lines = ["## Phase 0 CLI operator outcomes", "", f"Checkout `{commit}`.", ""]
    lines.extend(
        f"- **{label}** exited `{exit_code}`. {summary} "
        f"See `scientist-phase0-operator/{directory}/` in the `scientist-phase0-gate` artifact."
        for label, exit_code, summary, directory in rows
    )
    (evidence_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
