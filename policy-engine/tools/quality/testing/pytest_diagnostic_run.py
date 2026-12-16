"""Run and reopen a local pytest diagnostic without issuing a gate receipt.

The selected test files are trusted executable inputs. Their process, ordered
collection and phase stream remain separate evidence. Keep raw files in an
exclusive, external scratch directory for the lifetime of verification.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import uuid
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import ParseError

from _pytest.junitxml import mangle_test_address

from tools.quality.testing.process_budget import run_command
from tools.quality.testing.pytest_attempt_identity import parent_identity, verify_identity
from tools.quality.testing.report_test_economics import ReportInput, _parse_junit_report
from tools.quality.validation.repository_verification_inventory import (
    pytest_candidates,
    pytest_inventory_rows,
)

_ROOT = Path(__file__).resolve().parents[3]
_FILES = (
    "attempt.json",
    "collection.json",
    "phases.json",
    "junit.xml",
    "process/result.json",
    "process/command.log",
)
_PLUGIN = "tools.quality.testing.pytest_diagnostic_observer"
_CHILD = "import sys; sys.path.insert(0,sys.argv.pop(1)); import pytest; raise SystemExit(pytest.console_main())"


def _save(path: Path, payload: object) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, sort_keys=True, allow_nan=False)
        stream.write("\n")


def _digest(path: Path) -> str:
    if path.resolve(strict=True) != path.absolute() or not path.is_file():
        raise ValueError(f"expected ordinary evidence file: {path}")
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def _read(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError(f"invalid evidence object: {path.name}")
    return data


def _phases(reports: Sequence[Mapping[str, Any]]) -> str:
    """Classify one selected invocation without inferring a call from setup."""
    if not reports:
        return "unrun"
    phases = [row["when"] for row in reports]
    if phases not in (["setup", "call", "teardown"], ["setup", "teardown"]):
        return "incomplete"
    setup, *body, teardown = (row["outcome"] for row in reports)
    if (setup == "passed") != bool(body) or teardown not in {"passed", "failed", "skipped"}:
        return "incomplete"
    if teardown == "failed" and body == ["failed"]:
        return "call_failed_and_teardown_error"
    if teardown != "passed":
        return "teardown_error" if teardown == "failed" else "teardown_skipped"
    if setup != "passed":
        return {"failed": "setup_error", "skipped": "setup_skipped"}.get(setup, "incomplete")
    return {
        "passed": "passed",
        "skipped": "call_skipped",
        "failed": "call_failed",
        "xpassed": "unexpected_pass",
    }.get(body[0], "incomplete")


def _junit_name(node_id: str) -> str:
    *parents, name = mangle_test_address(node_id)
    return ".".join(parents) + "::" + name if parents else name


def _match_junit(
    path: Path,
    states: Mapping[str, str],
    collectors: Sequence[dict[str, Any]],
    grouped: Mapping[str, Sequence[Mapping[str, Any]]],
) -> bool:
    expected: Counter[tuple[str, str]] = Counter()
    count_adjustment = 0
    for node, state in states.items():
        if state in {"unrun", "incomplete"}:
            continue
        outcome = (
            "passed"
            if state in {"passed", "unexpected_pass"}
            else "skipped"
            if state.endswith("_skipped")
            else "failed"
        )
        expected[_junit_name(node), outcome] += 1
        # pytest counts a passing call and a subsequent teardown error as two
        # suite events in one XML case. A double failure has the inverse shape.
        if state == "call_failed_and_teardown_error":
            expected[_junit_name(node), "failed"] += 1
            count_adjustment -= 1
        elif state in {"teardown_error", "teardown_skipped"} and any(
            row["when"] == "call" and row["outcome"] in {"passed", "xpassed"}
            for row in grouped[node]
        ):
            count_adjustment += 1
    for row in collectors:
        if row["outcome"] in {"failed", "skipped"}:
            expected[_junit_name(row["node_id"]), row["outcome"]] += 1
    suites, cases = _parse_junit_report(ReportInput("child", path))
    (suite,) = suites
    observed = Counter((case.name, case.status) for case in cases)
    return (
        observed == expected
        and suite.tests == len(cases) + count_adjustment
        and suite.failures == sum(row.status == "failed" for row in cases)
        and suite.skipped == sum(row.status == "skipped" for row in cases)
    )


def _read_observer(
    directory: Path, available: set[str], problems: list[str]
) -> tuple[dict[str, Any], dict[str, Any]]:
    results = []
    for name in ("collection.json", "phases.json"):
        data: dict[str, Any] = {}
        if name in available:
            try:
                data = _read(directory / name)
            except (ValueError, OSError):
                problems.append("invalid:" + name)
            if data.get("errors") or not data:
                problems.append("observer_failure:" + name)
        results.append(data)
    return results[0], results[1]


def _terminal(
    process: Mapping[str, Any],
    states: Mapping[str, str],
    *,
    collection_error: bool,
    collect_only: bool,
    problems: list[str],
) -> str:
    reason = process["primary_reason"]
    if reason == "wall_time_cap":
        return "timeout"
    if reason in {"disk_floor_at_admission", "disk_floor_during_run", "rss_cap_observed"}:
        return "resource_stop"
    if reason:
        return "process_observation_error"
    if problems:
        return "incomplete_observation"
    if collection_error:
        return "collection_error"
    if not states:
        return "no_selected_nodes"
    if collect_only:
        return "collected_only"
    if all(outcome == "passed" for outcome in states.values()):
        return "passed"
    unique = set(states.values())
    return next(iter(unique)) if len(unique) == 1 else "mixed"


def _check_selectors(
    attempt: Mapping[str, Any],
    collected: Sequence[str],
    deselected: Sequence[str],
    problems: list[str],
) -> None:
    """Match explicit file, class, function and parameter selectors against actual IDs."""
    requested: dict[str, set[str]] = defaultdict(set)
    for selector in attempt["selectors"]:
        requested[selector.partition("::")[0]].add(selector)
    matched = set()
    for node in collected:
        path = node.partition("::")[0]
        selectors = requested.get(path, set())
        if path in selectors and len(selectors) == 1:
            continue
        hits = {
            item for item in selectors if node == item or node.startswith((item + "::", item + "["))
        }
        if not hits:
            problems.append("outside_requested_nodes")
            break
        matched.update(hits)
    if any(selector not in matched for selector in attempt["selectors"] if "::" in selector):
        problems.append("missing_requested_nodes")
    excludes = tuple(attempt["deselect"])
    if Counter(node for node in collected if node.startswith(excludes)) != Counter(deselected):
        problems.append("unexplained_deselection")


def _reconcile(
    attempt: dict[str, Any],
    process: dict[str, Any],
    collection: dict[str, Any],
    phases: dict[str, Any],
    directory: Path,
    available: set[str],
    problems: list[str],
) -> dict[str, Any]:
    selected = collection.get("selected", [])
    collected = collection.get("collected", [])
    deselected = collection.get("deselected", [])
    collectors = collection.get("collection_reports", [])
    collection_error = any(row["outcome"] == "failed" for row in collectors)
    if any(row["outcome"] == "skipped" for row in collectors):
        problems.append("collection_skipped")
    if collection and (
        collection.get("selector_reconciliation") != "complete"
        or any(
            collection.get(key)
            for key in (
                "outside_selected_paths",
                "unexpected_selected",
                "unreported_deselections",
                "unexpected_deselections",
            )
        )
    ):
        problems.append("unresolved_selector_scope")
    if collection and not collection_error:
        _check_selectors(attempt, collected, deselected, problems)
    if Counter(collected) != Counter(selected) + Counter(deselected) or len(set(collected)) != len(
        collected
    ):
        problems.append("selection_not_reconciled")
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in phases.get("phase_reports", []):
        grouped[row["node_id"]].append(row)
    if grouped.keys() - set(selected):
        problems.append("unselected_phase")
    states = {node: _phases(grouped.get(node, [])) for node in selected}
    collect_only = attempt["collect_only"]
    if "incomplete" in states.values() or (collect_only and grouped):
        problems.append("inconsistent_phases")
    if not collect_only and not collection_error and "unrun" in states.values():
        problems.append("missing_phases")
    exit_code = process["actual_exit_code"]
    if phases and exit_code != phases.get("pytest_exit_status"):
        problems.append("exit_mismatch")
    if not process["process_group_quiescence_observed"]:
        problems.append("unconfirmed_process_exit")
    failed = any(row["outcome"] == "failed" for group in grouped.values() for row in group)
    if collection_error:
        if exit_code not in {1, 2}:
            problems.append("collection_exit_mismatch")
    elif exit_code != (1 if failed else 0 if selected else 5):
        problems.append("unexpected_exit")
    if "junit.xml" in available:
        try:
            if not _match_junit(directory / "junit.xml", states, collectors, grouped):
                problems.append("junit_mismatch")
        except (ParseError, OSError, ValueError, TypeError):
            problems.append("invalid_junit")
    status = _terminal(
        process,
        states,
        collection_error=collection_error,
        collect_only=collect_only,
        problems=problems,
    )
    return {
        "status": status,
        "nodes": states,
        "no_body": [
            node for node in selected if not any(row["when"] == "call" for row in grouped[node])
        ],
        "unrun_reason": status if "unrun" in states.values() or not states else None,
        "process_stop": process["primary_reason"],
        "exit": exit_code,
        "collection_error": collection_error,
        "problems": problems,
    }


def replay_attempt(directory: Path, *, attempt_id: str) -> dict[str, Any]:
    """Reopen observed files against the original selected inputs before counting."""
    path = directory.resolve(strict=True)
    receipt = _read(path / "receipt.json")
    if receipt["attempt_id"] != attempt_id or set(receipt["evidence"]) != set(_FILES):
        raise ValueError("foreign attempt or incomplete file inventory")
    problems: list[str] = []
    available = set()
    for name, expected in receipt["evidence"].items():
        file = path / name
        if expected is None or not file.exists():
            problems.append("missing:" + name)
        elif _digest(file) != expected:
            problems.append("changed:" + name)
        else:
            available.add(name)
    if not {"attempt.json", "process/result.json"} <= available:
        raise ValueError("cannot establish attempt or process identity")
    attempt = _read(path / "attempt.json")
    process = _read(path / "process/result.json")
    if (
        attempt["attempt_id"] != attempt_id
        or attempt["directory"] != str(path)
        or attempt["argv"][-len(attempt["selectors"]) :] != attempt["selectors"]
        or attempt["selected"] != attempt["parent_identity"]["selected_paths"]
        or attempt["input_witness"]
        != {"identity_sha256": attempt["parent_identity"]["identity_sha256"]}
        or process["command"] != attempt["argv"]
        or process["cwd"] != attempt["cwd"]
        or any(process[key] != value for key, value in attempt["caps"].items())
    ):
        raise ValueError("process disagrees with selected attempt")
    collection, phases = _read_observer(path, available, problems)
    if collection and (
        collection.get("schema_version") != "policyos.pytest.diagnostic_collection.v1"
        or collection.get("pytest_arguments") != attempt["argv"][5:]
        or collection.get("cwd") != attempt["cwd"]
        or collection.get("attempt")
        != {
            key: attempt[key]
            for key in ("attempt_id", "profile", "job", "repeat", "selected", "input_witness")
        }
        or collection.get("attempt_current_sha256") != receipt["evidence"]["attempt.json"]
        or collection["attempt_id"] != attempt_id
        or collection["attempt_sha256"] != receipt["evidence"]["attempt.json"]
    ):
        raise ValueError("foreign collection")
    if phases and (
        phases.get("schema_version") != "policyos.pytest.diagnostic_phases.v1"
        or phases.get("attempt_sha256") != receipt["evidence"]["attempt.json"]
        or phases["attempt_id"] != attempt_id
        or phases["collection_sha256"] != receipt["evidence"]["collection.json"]
    ):
        raise ValueError("foreign phase stream")
    cwd = Path(attempt["cwd"])
    scope = attempt["candidate_scope"]
    if scope is not None:
        parent = attempt["parent_identity"]
        if (
            scope["head"] != parent["repository"]["head"]
            or any(row["git_status"] != "clean" for row in parent["selected"])
            or _candidate_batch(cwd, scope["batch"], scope["head"]) != (attempt["selectors"], scope)
        ):
            raise ValueError("candidate set changed")
    child = collection.get("child_identity")
    if child:
        verify_identity(cwd=cwd, parent=attempt["parent_identity"], child=child)
        if child["blocking_unknowns"] or attempt["parent_identity"]["blocking_unknowns"]:
            problems.append("unresolved_inputs")
    else:
        problems.append("child_identity_unavailable")
    inventory = (
        pytest_inventory_rows(
            root=cwd, attempt=attempt, collection=collection, phases=phases or None
        )
        if collection
        else []
    )
    if any(row["integrity_issues"] for row in inventory):
        problems.append("inventory_integrity")
    result = _reconcile(attempt, process, collection, phases, path, available, problems)
    empty = [
        row["path"] for row in inventory if row["selected_path"] and row["node_state"] == "empty"
    ]
    if empty and result["status"] in {"passed", "collected_only"}:
        result["status"] = "mixed"
        result["unrun_reason"] = "empty_selected_files"
    return {
        **{key: attempt[key] for key in ("attempt_id", "profile", "job", "repeat", "selected")},
        **result,
        "inventory": inventory,
        "empty_selected_files": empty,
        "candidate_scope": scope,
        "sources": receipt["evidence"],
        "unresolved_by_construction": [
            "No coverage outside the selected test files or observed process group",
            "RSS and progress are sampled, not a complete timeline",
            "Undeclared data, environment and external services are unknown",
            "Local diagnostic only, no admission or scientific authority",
        ],
    }


def _candidate_batch(cwd: Path, number: int, revision: str) -> tuple[list[str], dict[str, Any]]:
    """Select one small, reproducible part of the complete committed file set."""
    candidates = pytest_candidates(cwd)
    size = 16
    count = (len(candidates) + size - 1) // size
    if not revision or not 1 <= number <= count:
        raise ValueError(f"expected an exact commit and a candidate batch from 1 to {count}")
    paths = candidates[(number - 1) * size : number * size]
    return paths, {
        "batch": number,
        "batches": count,
        "size_limit": size,
        "head": revision,
        "candidate_count": len(candidates),
        "paths_sha256": hashlib.sha256(
            b"\0".join(path.encode() for path in candidates)
        ).hexdigest(),
    }


def run_attempt(
    *,
    cwd: Path,
    directory: Path,
    selectors: Sequence[str],
    profile: str,
    job: str,
    repeat: int = 1,
    candidate_batch: int | None = None,
    at_commit: str | None = None,
    inputs: Sequence[Path] = (),
    collect_only: bool = False,
    deselect: Sequence[str] = (),
    wall_seconds: float,
    max_rss_bytes: int,
    disk_floor_bytes: int,
) -> dict[str, Any]:
    """Launch one selected child in fresh scratch and read its persisted result."""
    cwd = cwd.resolve(strict=True)
    batch = None
    if candidate_batch is not None or at_commit is not None:
        if selectors or candidate_batch is None or at_commit is None:
            raise ValueError("a pinned batch replaces standalone selectors")
        selectors, batch = _candidate_batch(cwd, candidate_batch, at_commit)
    if not selectors or repeat < 1 or not profile.strip() or not job.strip():
        raise ValueError("a named job, profile, repeat and selectors are required")
    files = list(dict.fromkeys(node.split("::", 1)[0] for node in selectors))
    for name in files:
        source = cwd / name
        if (
            not name
            or name.startswith("-")
            or Path(name).is_absolute()
            or source.resolve() != source
            or not source.is_file()
            or source.suffix != ".py"
        ):
            raise ValueError(f"expected relative Python file in the selected tree: {name}")
    grounds = parent_identity(cwd=cwd, selected=files, inputs=inputs)
    if batch and (
        grounds["repository"]["head"] != at_commit
        or any(row["git_status"] != "clean" for row in grounds["selected"])
    ):
        raise ValueError("candidate batch differs from its pinned commit")
    directory = directory.absolute()
    if (
        directory.resolve() != directory
        or directory.is_relative_to(cwd)
        or directory.is_relative_to(_ROOT)
    ):
        raise ValueError("use a fresh external diagnostic directory")
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    attempt_id = uuid.uuid4().hex
    argv = [
        sys.executable,
        "-B",
        "-c",
        _CHILD,
        str(_ROOT),
        "-p",
        _PLUGIN,
        "--diagnostic-dir=" + str(directory),
        "--junitxml=" + str(directory / "junit.xml"),
        "-o",
        "cache_dir=" + str(directory / "cache"),
        "--tb=short",
        *(["--collect-only"] if collect_only else []),
        *("--deselect=" + item for item in deselect),
        *selectors,
    ]
    attempt = {
        "attempt_id": attempt_id,
        "profile": profile,
        "job": job,
        "repeat": repeat,
        "cwd": str(cwd),
        "directory": str(directory),
        "argv": argv,
        "selected": files,
        "selectors": list(selectors),
        "deselect": list(deselect),
        "collect_only": collect_only,
        "parent_identity": grounds,
        "candidate_scope": batch,
        "caps": {
            "wall_seconds_limit": wall_seconds,
            "rss_cap_bytes": max_rss_bytes,
            "disk_floor_bytes": disk_floor_bytes,
        },
    }
    attempt["input_witness"] = {"identity_sha256": attempt["parent_identity"]["identity_sha256"]}
    _save(directory / "attempt.json", attempt)
    original = _digest(directory / "attempt.json")
    run_command(
        argv,
        cwd=cwd,
        output_dir=directory / "process",
        max_rss_bytes=max_rss_bytes,
        wall_seconds=wall_seconds,
        disk_floor_bytes=disk_floor_bytes,
        sample_interval_seconds=0.1,
    )
    evidence = {
        name: (_digest(directory / name) if (directory / name).exists() else None)
        for name in _FILES
    }
    if evidence["attempt.json"] != original:
        raise ValueError("changed attempt during execution")
    _save(directory / "receipt.json", {"attempt_id": attempt_id, "evidence": evidence})
    result = replay_attempt(directory, attempt_id=attempt_id)
    _save(directory / "observation.json", result)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    """Collect or execute diagnostics with explicit profile and local caps."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cwd", type=Path, default=Path.cwd())
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--input", dest="inputs", action="append", type=Path, default=[])
    parser.add_argument("--deselect", action="append", default=[])
    parser.add_argument("--wall-seconds", type=float, required=True)
    parser.add_argument("--max-rss-bytes", type=int, required=True)
    parser.add_argument("--disk-floor-bytes", type=int, required=True)
    parser.add_argument("--collect-only", action="store_true")
    parser.add_argument(
        "--candidate-batch",
        type=int,
        help="One-based slice of committed candidates. Use with --at-commit and repeat through candidate_scope.batches.",
    )
    parser.add_argument("--at-commit", help="Full Git commit ID required for a candidate batch.")
    parser.add_argument("selectors", nargs="*")
    args = vars(parser.parse_args(argv))
    report = run_attempt(**args)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if report["status"] in {"passed", "collected_only"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
