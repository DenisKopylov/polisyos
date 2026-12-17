from __future__ import annotations

import ast
import copy
import dataclasses
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import textwrap
from datetime import datetime
from decimal import Decimal
from pathlib import Path, PurePosixPath

import pytest

from tools.lib import timing as timing_lib
from tools.lib.timing import (
    DEFAULT_HEALTHY_TERMINAL_EXIT_CODES,
    DEFAULT_TIMING_RETENTION,
    MIN_SAMPLES_FOR_P95,
    SAMPLE_ADMISSION_PREDICATE_ID,
    SAMPLE_ADMISSION_PREDICATE_IDS,
    ToolRunRecord,
    _coerce_record,
    admit_duration_sample,
    append_timing_record,
    budget_basis_for,
    default_timing_log_path,
    derive_timing_budget_lanes,
    healthy_terminal_exit_codes_for,
    load_healthy_terminal_declarations,
    load_timing_budget_catalog,
    load_timing_budget_catalog_data,
    percentile_ms,
    read_timing_records,
    summarize_timing_budget_lanes,
    summarize_timing_records,
    timing_key_for,
    uncatalogued_timing_lanes,
)
from tools.quality.testing.run_timed_suite import _bound_execution_receipt

REPO_ROOT = Path(__file__).resolve().parents[3]
VALIDATION_ROOT = REPO_ROOT / "tools" / "quality" / "validation"
TIMED_SUITE_RUNNER = REPO_ROOT / "tools" / "quality" / "testing" / "run_timed_suite.py"
TIMING_BUDGET_CATALOG = REPO_ROOT / "tools" / "quality" / "timing_budgets.json"
_TIMING_MARKER = "_TIMING_STARTED_AT"
_PYTEST_COLLECTION_TIMEOUT_SECONDS = 600


def _run_direct_guard(path: Path, *args: str, timing_log: Path) -> subprocess.CompletedProcess[str]:
    """Run a direct guard with an isolated real timing log."""

    environment = os.environ.copy()
    environment["POLISYOS_TOOLS_TIMING_LOG"] = str(timing_log)
    return subprocess.run(  # noqa: S603 - trusted repository-local validator subprocess.
        [sys.executable, str(path), *args],
        cwd=REPO_ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )


def _records(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _is_main_guard(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.If)
        and isinstance(node.test, ast.Compare)
        and isinstance(node.test.left, ast.Name)
        and node.test.left.id == "__name__"
        and len(node.test.ops) == 1
        and isinstance(node.test.ops[0], ast.Eq)
        and len(node.test.comparators) == 1
        and isinstance(node.test.comparators[0], ast.Constant)
        and node.test.comparators[0].value == "__main__"
    )


def _is_real_argv_slice(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Attribute)
        and isinstance(node.value.value, ast.Name)
        and node.value.value.id == "sys"
        and node.value.attr == "argv"
        and isinstance(node.slice, ast.Slice)
        and isinstance(node.slice.lower, ast.Constant)
        and node.slice.lower.value == 1
        and node.slice.upper is None
        and node.slice.step is None
    )


def _direct_timing_contract_violations(source: str) -> list[str]:
    """Return structural timing contract violations for a direct guard entry."""

    tree = ast.parse(source)
    violations: list[str] = []
    marker_import_indexes = [
        index
        for index, node in enumerate(tree.body)
        if isinstance(node, ast.ImportFrom)
        and node.module == "time"
        and any(
            imported.name == "perf_counter" and imported.asname == "_timing_perf_counter"
            for imported in node.names
        )
    ]
    marker_indexes = [
        index
        for index, node in enumerate(tree.body)
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == _TIMING_MARKER
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "_timing_perf_counter"
        and not node.value.args
        and not node.value.keywords
    ]
    if len(marker_import_indexes) != 1 or len(marker_indexes) != 1:
        violations.append("missing_exact_early_timing_marker")
    else:
        marker_import_index = marker_import_indexes[0]
        marker_index = marker_indexes[0]
        if marker_import_index >= marker_index:
            violations.append("timing_marker_precedes_clock_import")
        prior_runtime_nodes = [
            node
            for node in tree.body[:marker_import_index]
            if not (
                isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            )
            and not (isinstance(node, ast.ImportFrom) and node.module == "__future__")
        ]
        if prior_runtime_nodes or marker_index != marker_import_index + 1:
            violations.append("timing_marker_is_not_before_module_startup")

    wrapper_bindings = {
        imported.asname or imported.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module == "tools.lib.timing"
        for imported in node.names
        if imported.name == "run_timed_entrypoint"
    }
    if wrapper_bindings != {"run_timed_entrypoint"}:
        violations.append("missing_canonical_wrapper_import")

    main_guards = [node for node in tree.body if _is_main_guard(node)]
    if len(main_guards) != 1:
        violations.append("main_guard_count")
        return violations

    main_guard = main_guards[0]
    direct_wrapper_calls = [
        node
        for node in ast.walk(main_guard)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in wrapper_bindings
    ]
    authority_calls = [
        node
        for node in ast.walk(main_guard)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "authority_main"
    ]

    delegated = not direct_wrapper_calls and len(authority_calls) == 1
    if len(direct_wrapper_calls) == 1 and not authority_calls:
        entry_call = direct_wrapper_calls[0]
        wrapper_call = entry_call
    elif delegated:
        entry_call = authority_calls[0]
        if not (
            len(entry_call.args) == 1
            and not entry_call.keywords
            and _is_real_argv_slice(entry_call.args[0])
        ):
            violations.append("authority_main_does_not_receive_real_argv")
        authority_defs = [
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "authority_main"
        ]
        if len(authority_defs) != 1:
            violations.append("authority_main_definition_count")
            return violations
        authority = authority_defs[0]
        if isinstance(authority, ast.AsyncFunctionDef):
            violations.append("authority_main_must_be_synchronous")
        if any(isinstance(node, (ast.Yield, ast.YieldFrom)) for node in ast.walk(authority)):
            violations.append("authority_main_must_not_be_generator")
        parameters = authority.args
        if not (
            len(parameters.args) == 1
            and parameters.args[0].arg == "argv"
            and not parameters.posonlyargs
            and parameters.vararg is None
            and not parameters.kwonlyargs
            and parameters.kwarg is None
            and not parameters.defaults
            and not parameters.kw_defaults
            and not authority.decorator_list
        ):
            violations.append("authority_main_signature")

        authority_body = list(authority.body)
        if (
            authority_body
            and isinstance(authority_body[0], ast.Expr)
            and isinstance(authority_body[0].value, ast.Constant)
            and isinstance(authority_body[0].value.value, str)
        ):
            authority_body = authority_body[1:]
        wrapper_calls = [
            node
            for node in ast.walk(authority)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in wrapper_bindings
        ]
        if len(wrapper_calls) != 1:
            violations.append("wrapper_call_count")
            return violations
        wrapper_call = wrapper_calls[0]
        if not (
            len(authority_body) == 1
            and isinstance(authority_body[0], ast.Return)
            and authority_body[0].value is wrapper_call
        ):
            violations.append("authority_main_does_not_return_wrapper_result")
    else:
        violations.append("wrapper_call_count")
        return violations

    system_exit_raises = [
        node
        for node in ast.walk(main_guard)
        if isinstance(node, ast.Raise)
        and isinstance(node.exc, ast.Call)
        and isinstance(node.exc.func, ast.Name)
        and node.exc.func.id == "SystemExit"
        and len(node.exc.args) == 1
        and node.exc.args[0] is entry_call
    ]
    if len(system_exit_raises) != 1:
        violations.append("wrapper_result_not_raised_through_system_exit")
    allowed_prefix = all(
        isinstance(node, ast.Import)
        and len(node.names) == 1
        and node.names[0].name == "sys"
        and node.names[0].asname is None
        for node in main_guard.body[:-1]
    )
    if not (
        allowed_prefix
        and main_guard.body
        and len(system_exit_raises) == 1
        and main_guard.body[-1] is system_exit_raises[0]
    ):
        violations.append("main_guard_not_exact_wrapper_exit")

    if not (
        len(wrapper_call.args) == 1
        and isinstance(wrapper_call.args[0], ast.Name)
        and wrapper_call.args[0].id == "main"
    ):
        violations.append("wrapper_does_not_receive_real_main")
    keyword_items = wrapper_call.keywords
    keywords = {keyword.arg: keyword.value for keyword in keyword_items if keyword.arg}
    if len(keyword_items) != 3 or any(keyword.arg is None for keyword in keyword_items):
        violations.append("wrapper_keyword_contract_not_exact")
    script_path = keywords.get("script_path")
    if not (isinstance(script_path, ast.Name) and script_path.id == "__file__"):
        violations.append("wrapper_does_not_receive_real_script_path")
    argv = keywords.get("argv")
    real_argv = (
        isinstance(argv, ast.Name) and argv.id == "argv"
        if delegated
        else argv is not None and _is_real_argv_slice(argv)
    )
    if not real_argv:
        violations.append("wrapper_does_not_receive_real_argv")
    started = keywords.get("started_perf_counter")
    if not (isinstance(started, ast.Name) and started.id == _TIMING_MARKER):
        violations.append("wrapper_does_not_receive_early_timing_marker")
    return violations


_SOURCE_REF_RE = re.compile(r"(?P<path>.+):(?P<start>[1-9]\d*)(?:-(?P<end>[1-9]\d*))?")
_DURATION_RE = re.compile(
    r"(?<![\w.])(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>milliseconds?|ms|seconds?|secs?|s)\b",
    re.IGNORECASE,
)
_SECONDS_FIELD_RE = re.compile(
    r"(?:wall_time_seconds|validator_wall_time_seconds)=(?P<value>\d+(?:\.\d+)?)"
)


def _source_ref_excerpt(
    timing_key: str,
    source_ref: str,
) -> tuple[Path, str, int, int] | str:
    """Resolve one exact repository-local source reference or return its violation."""

    match = _SOURCE_REF_RE.fullmatch(source_ref)
    if match is None:
        return f"{timing_key}:invalid_source_ref:{source_ref}"
    source_path = (REPO_ROOT / match.group("path")).resolve()
    try:
        source_path.relative_to(REPO_ROOT)
        lines = source_path.read_text(encoding="utf-8").splitlines()
    except OSError, ValueError:
        return f"{timing_key}:unreadable_source_ref:{source_ref}"
    start = int(match.group("start"))
    end = int(match.group("end") or start)
    if start > end or end > len(lines):
        return f"{timing_key}:invalid_source_range:{source_ref}"
    return source_path, "\n".join(lines[start - 1 : end]), start, end


def _lane_workload_identity_markers(lane: dict[str, object]) -> tuple[str, ...]:
    """Derive command/tool identity tokens independently of an action flag."""

    command = lane.get("command")
    tool = lane.get("tool")
    assert isinstance(command, str)
    assert isinstance(tool, str)
    tokens = shlex.split(command)
    markers: list[str] = []
    for index, argument in enumerate(tokens[:-1]):
        if argument == "run":
            markers.append(tokens[index + 1])
    script_indexes = [index for index, token in enumerate(tokens) if token.endswith(".py")]
    markers.extend(Path(tokens[index]).name for index in script_indexes)
    markers.append(tool.rsplit(".", 1)[-1])
    return tuple(dict.fromkeys(marker for marker in markers if marker))


def _normalized_workload_text(value: str) -> str:
    """Normalize punctuation without weakening token order or word identity."""

    return " ".join(re.findall(r"[a-z0-9]+", value.casefold()))


def _live_pytest_node_map(test_paths: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    """Collect the exact live node map with the lock-bound interpreter and plugins."""

    assert Path(sys.prefix).resolve() == (REPO_ROOT / ".venv").resolve()
    collector = textwrap.dedent(
        """
        import json
        import sys

        import pytest

        _MARKER = "__policyos_pytest_node_map__="
        _PATHS = tuple(sys.argv[1:])


        class Collector:
            def pytest_collection_finish(self, session):
                node_map = {
                    path: [
                        item.nodeid
                        for item in session.items
                        if item.nodeid.startswith(path + "::")
                    ]
                    for path in _PATHS
                }
                print(_MARKER + json.dumps(node_map, separators=(",", ":")))


        raise SystemExit(
            pytest.main(["--collect-only", "-q", *_PATHS], plugins=[Collector()])
        )
        """
    )
    completed = subprocess.run(  # noqa: S603 - fixed lock-bound interpreter and paths.
        [sys.executable, "-c", collector, *test_paths],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=_PYTEST_COLLECTION_TIMEOUT_SECONDS,
    )
    if completed.returncode != 0:
        raise ValueError(
            "live pytest collection failed: "
            f"exit={completed.returncode} stderr={completed.stderr.strip()}"
        )
    marker = "__policyos_pytest_node_map__="
    records = [
        line.removeprefix(marker)
        for line in completed.stdout.splitlines()
        if line.startswith(marker)
    ]
    if len(records) != 1:
        raise ValueError("live pytest collection did not emit exactly one node map")
    payload = json.loads(records[0])
    if not isinstance(payload, dict) or set(payload) != set(test_paths):
        raise ValueError("live pytest collection emitted the wrong path set")
    node_map = {
        path: tuple(payload[path])
        for path in test_paths
        if isinstance(payload[path], list)
        and all(isinstance(node_id, str) for node_id in payload[path])
    }
    if set(node_map) != set(test_paths) or not all(node_map.values()):
        raise ValueError("live pytest collection emitted an empty or malformed node map")
    flattened = [node_id for path in test_paths for node_id in node_map[path]]
    if len(flattened) != len(set(flattened)):
        raise ValueError("live pytest collection emitted duplicate node IDs")
    return node_map


def _pytest_execution_receipt_record(
    lane: dict[str, object],
    entry: dict[str, object],
    *,
    allow_stale_identity: bool = False,
) -> tuple[object, list[str]]:
    """Validate a same-child pytest envelope and return its canonical record bytes."""

    timing_key = lane["timing_key"]
    assert isinstance(timing_key, str)
    violations: list[str] = []
    if entry.get("schema_version") != "policyos.timing.pytest_execution_receipt.v1":
        violations.append(f"{timing_key}:uncited_tool_run_record:receipt_schema")
    attempt_id = entry.get("attempt_id")
    if not isinstance(attempt_id, str) or re.fullmatch(r"[0-9a-f]{32}", attempt_id) is None:
        violations.append(f"{timing_key}:uncited_tool_run_record:receipt_attempt")
    if entry.get("timing_key") != timing_key:
        violations.append(f"{timing_key}:uncited_tool_run_record:receipt_timing_key")
    if entry.get("cwd") != ".":
        violations.append(f"{timing_key}:uncited_tool_run_record:receipt_cwd")
    command = lane.get("command")
    argv = entry.get("argv")
    if (
        not isinstance(command, str)
        or not isinstance(argv, list)
        or any(not isinstance(argument, str) for argument in argv)
        or argv != shlex.split(command)
    ):
        violations.append(f"{timing_key}:uncited_tool_run_record:receipt_argv")

    raw_record = entry.get("tool_run_record")
    record_digest = entry.get("tool_run_record_digest")
    if not isinstance(raw_record, str) or record_digest != (
        "sha256:" + hashlib.sha256(raw_record.encode("utf-8")).hexdigest()
    ):
        violations.append(f"{timing_key}:uncited_tool_run_record:receipt_record_digest")

    workload_identity = entry.get("workload_identity")
    if workload_identity != lane.get("workload_identity") and not allow_stale_identity:
        violations.append(f"{timing_key}:uncited_tool_run_record:receipt_identity")
    node_map_payload = entry.get("node_ids_by_path")
    test_paths = (
        workload_identity.get("test_paths") if isinstance(workload_identity, dict) else None
    )
    if (
        not isinstance(test_paths, list)
        or any(not isinstance(path, str) for path in test_paths)
        or not isinstance(node_map_payload, dict)
        or set(node_map_payload) != set(test_paths)
        or any(
            not isinstance(node_ids, list)
            or not node_ids
            or any(
                not isinstance(node_id, str) or not node_id.startswith(f"{path}::")
                for node_id in node_ids
            )
            for path, node_ids in node_map_payload.items()
        )
    ):
        violations.append(f"{timing_key}:uncited_tool_run_record:receipt_node_map")
    else:
        flattened = [node_id for path in test_paths for node_id in node_map_payload[path]]
        expected_digest = workload_identity.get("node_map_digest")
        if (
            len(flattened) != len(set(flattened))
            or timing_lib.pytest_node_map_digest(node_map_payload) != expected_digest
        ):
            violations.append(f"{timing_key}:uncited_tool_run_record:receipt_node_map")
    return raw_record, violations


def _preserved_tool_run_record_duration(
    lane: dict[str, object],
    *,
    evidence_path: Path,
    excerpt: str,
    start: int,
    end: int,
    expected_admitted: bool = True,
) -> tuple[Decimal, list[str]] | None:
    """Parse a preserved timing-evidence wrapper and verify its admission posture."""

    try:
        evidence_path.relative_to(REPO_ROOT / "docs" / "superpowers" / "timing-evidence")
    except ValueError:
        return None

    timing_key = lane["timing_key"]
    assert isinstance(timing_key, str)
    if end != start:
        return Decimal("NaN"), [f"{timing_key}:uncited_tool_run_record:source_range"]
    try:
        entry = json.loads(excerpt)
    except json.JSONDecodeError:
        return Decimal("NaN"), [f"{timing_key}:uncited_tool_run_record:wrapper"]
    if not isinstance(entry, dict):
        return Decimal("NaN"), [f"{timing_key}:uncited_tool_run_record:wrapper_fields"]

    violations: list[str] = []
    legacy_fields = {"salvaged_at", "source_path", "source_line", "raw"}
    execution_receipt_fields = {
        "argv",
        "attempt_id",
        "cwd",
        "node_ids_by_path",
        "schema_version",
        "timing_key",
        "tool_run_record",
        "tool_run_record_digest",
        "workload_identity",
    }
    if set(entry) == legacy_fields:
        salvaged_at = entry["salvaged_at"]
        if not isinstance(salvaged_at, str) or not salvaged_at.strip():
            violations.append(f"{timing_key}:uncited_tool_run_record:salvaged_at")
        else:
            try:
                datetime.fromisoformat(salvaged_at)
            except ValueError:
                violations.append(f"{timing_key}:uncited_tool_run_record:salvaged_at")
        source_path = entry["source_path"]
        if not isinstance(source_path, str) or not source_path.strip():
            violations.append(f"{timing_key}:uncited_tool_run_record:source_path")
        else:
            rendered_source_path = PurePosixPath(source_path)
            if rendered_source_path.is_absolute() or ".." in rendered_source_path.parts:
                violations.append(f"{timing_key}:uncited_tool_run_record:source_path")
        source_line = entry["source_line"]
        if isinstance(source_line, bool) or not isinstance(source_line, int) or source_line <= 0:
            violations.append(f"{timing_key}:uncited_tool_run_record:source_line")
        raw = entry["raw"]
    elif set(entry) == execution_receipt_fields:
        raw, receipt_violations = _pytest_execution_receipt_record(
            lane,
            entry,
            allow_stale_identity=not expected_admitted,
        )
        violations.extend(receipt_violations)
    else:
        return Decimal("NaN"), [f"{timing_key}:uncited_tool_run_record:wrapper_fields"]
    if not isinstance(raw, str) or not raw.strip():
        violations.append(f"{timing_key}:uncited_tool_run_record:raw")
        return Decimal("NaN"), violations
    try:
        record_payload = json.loads(raw)
    except json.JSONDecodeError:
        violations.append(f"{timing_key}:uncited_tool_run_record:raw")
        return Decimal("NaN"), violations
    if not isinstance(record_payload, dict) or set(record_payload) != {
        field.name for field in dataclasses.fields(ToolRunRecord)
    }:
        violations.append(f"{timing_key}:uncited_tool_run_record:shape")
        return Decimal("NaN"), violations
    try:
        record = _coerce_record(record_payload)
        duration_ms = Decimal(str(record.duration_ms))
    except TypeError, ValueError:
        violations.append(f"{timing_key}:uncited_tool_run_record:shape")
        return Decimal("NaN"), violations
    expected_fields = {"tool": lane["tool"], "mode": lane["mode"], "regime": lane["regime"]}
    for field, expected in expected_fields.items():
        if getattr(record, field) != expected:
            violations.append(f"{timing_key}:uncited_tool_run_record:{field}")
    if (
        not expected_admitted
        and entry.get("workload_identity") != lane.get("workload_identity")
        and (record.status != "failed" or record.exit_code == 0)
    ):
        violations.append(f"{timing_key}:uncited_tool_run_record:stale_identity_not_failed_history")
    if record.category not in {record.tool.split(".", 1)[0], "external"}:
        violations.append(f"{timing_key}:uncited_tool_run_record:category")
    declarations = load_healthy_terminal_declarations()
    admission = admit_duration_sample(
        record,
        healthy_terminal_exit_codes=healthy_terminal_exit_codes_for(
            record.tool,
            record.mode,
            declarations,
        ),
    )
    if expected_admitted and not admission.admitted:
        violations.append(f"{timing_key}:uncited_tool_run_record:admission:{admission.reason}")
    if not expected_admitted and admission.admitted:
        violations.append(f"{timing_key}:unexpected_admitted_nonreceipt")
    return duration_ms, violations


def _catalog_evidence_violations(payload: dict[str, object]) -> list[str]:
    """Return samples not positionally bound to their cited workload receipt."""

    violations: list[str] = []
    lanes = payload.get("lanes")
    assert isinstance(lanes, list)
    for lane in lanes:
        assert isinstance(lane, dict)
        source_refs = lane.get("source_refs")
        assert isinstance(source_refs, list)
        samples_ms = lane.get("samples_ms")
        assert isinstance(samples_ms, list)
        timing_key = lane.get("timing_key")
        assert isinstance(timing_key, str)
        if not samples_ms:
            if lane.get("workload_identity") is None:
                continue
            if len(source_refs) != 1:
                violations.append(f"{timing_key}:nonreceipt_source_cardinality:{len(source_refs)}")
                continue
            source_ref = source_refs[0]
            assert isinstance(source_ref, str)
            resolved_ref = _source_ref_excerpt(timing_key, source_ref)
            if isinstance(resolved_ref, str):
                violations.append(resolved_ref)
                continue
            source_path, excerpt, start, end = resolved_ref
            preserved_record = _preserved_tool_run_record_duration(
                lane,
                evidence_path=source_path,
                excerpt=excerpt,
                start=start,
                end=end,
                expected_admitted=False,
            )
            if preserved_record is None:
                violations.append(f"{timing_key}:nonreceipt_not_preserved_tool_run_record")
                continue
            _, record_violations = preserved_record
            violations.extend(record_violations)
            continue
        if len(source_refs) != len(samples_ms):
            violations.append(
                f"{timing_key}:sample_source_cardinality:{len(samples_ms)}:{len(source_refs)}"
            )
            continue
        for sample, source_ref in zip(samples_ms, source_refs, strict=True):
            assert isinstance(source_ref, str)
            resolved_ref = _source_ref_excerpt(timing_key, source_ref)
            if isinstance(resolved_ref, str):
                violations.append(resolved_ref)
                continue
            source_path, excerpt, start, end = resolved_ref
            mode = lane.get("mode")
            assert isinstance(mode, str)
            preserved_record = _preserved_tool_run_record_duration(
                lane,
                evidence_path=source_path,
                excerpt=excerpt,
                start=start,
                end=end,
            )
            if preserved_record is not None:
                cited_duration_ms, record_violations = preserved_record
                violations.extend(record_violations)
                if Decimal(str(sample)) != cited_duration_ms:
                    violations.append(f"{timing_key}:uncited_sample:{sample}")
                continue
            workload_markers = _lane_workload_identity_markers(lane)
            normalized_excerpt = f" {_normalized_workload_text(excerpt)} "
            if not any(
                f" {_normalized_workload_text(marker)} " in normalized_excerpt
                for marker in workload_markers
            ):
                violations.append(
                    f"{timing_key}:uncited_workload_identity:{'|'.join(workload_markers)}"
                )
            if mode != "default":
                workload_marker = f"--{mode}"
                if workload_marker not in excerpt:
                    violations.append(f"{timing_key}:uncited_workload:{workload_marker}")
            cited_milliseconds: set[Decimal] = set()
            for duration_match in _DURATION_RE.finditer(excerpt):
                duration = Decimal(duration_match.group("value"))
                if duration_match.group("unit").casefold().startswith(("s", "second")):
                    duration *= 1000
                cited_milliseconds.add(duration)
            cited_milliseconds.update(
                Decimal(duration_match.group("value")) * 1000
                for duration_match in _SECONDS_FIELD_RE.finditer(excerpt)
            )
            rendered_sample = Decimal(str(sample))
            if rendered_sample not in cited_milliseconds:
                violations.append(f"{timing_key}:uncited_sample:{sample}")
    return violations


def _timed_cli_parser_scopes(tree: ast.Module) -> dict[str, tuple[ast.AST, ...]]:
    """Bind each timed parser call to its entrypoint and parser builder."""

    functions = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    scopes: dict[str, tuple[ast.AST, ...]] = {}
    for entrypoint_name, entrypoint in functions.items():
        parse_calls = [
            node
            for node in ast.walk(entrypoint)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "parse_args_for_timing"
        ]
        if not parse_calls:
            continue
        parser_scopes: list[ast.AST] = [entrypoint]
        for call in parse_calls:
            if not call.args or not isinstance(call.args[0], ast.Call):
                continue
            builder = call.args[0].func
            if isinstance(builder, ast.Name) and builder.id in functions:
                parser_scope = functions[builder.id]
                if parser_scope not in parser_scopes:
                    parser_scopes.append(parser_scope)
        scopes[entrypoint_name] = tuple(parser_scopes)
    return scopes


def _direct_cli_options() -> dict[tuple[str, str], tuple[dict[str, bool], set[str]]]:
    """Derive each timed parser's action/context options from its own declarations."""

    surfaces: dict[tuple[str, str], tuple[dict[str, bool], set[str]]] = {}
    for path in sorted(VALIDATION_ROOT.glob("check_layer3_gy_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for entrypoint_name, parser_scopes in _timed_cli_parser_scopes(tree).items():
            scoped_nodes = [node for scope in parser_scopes for node in ast.walk(scope)]
            group_names: set[str] = set()
            for node in scoped_nodes:
                if not isinstance(node, (ast.Assign, ast.AnnAssign)) or not isinstance(
                    node.value, ast.Call
                ):
                    continue
                if (
                    isinstance(node.value.func, ast.Attribute)
                    and node.value.func.attr == "add_mutually_exclusive_group"
                ):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        if isinstance(target, ast.Name):
                            group_names.add(target.id)

            option_destinations: dict[str, str] = {}
            group_options: set[str] = set()
            boolean_options: set[str] = set()
            value_taking: dict[str, bool] = {}
            for node in scoped_nodes:
                if not (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "add_argument"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                    and node.args[0].value.startswith("--")
                ):
                    continue
                names = [
                    argument.value[2:]
                    for argument in node.args
                    if isinstance(argument, ast.Constant)
                    and isinstance(argument.value, str)
                    and argument.value.startswith("--")
                ]
                if not names:
                    continue
                keywords = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg}
                declared_dest = keywords.get("dest")
                inferred_dest = (
                    declared_dest.value
                    if isinstance(declared_dest, ast.Constant)
                    and isinstance(declared_dest.value, str)
                    else names[0].replace("-", "_")
                )
                action = keywords.get("action")
                is_store_true = isinstance(action, ast.Constant) and action.value == "store_true"
                is_mode_group = (
                    isinstance(node.func.value, ast.Name) and node.func.value.id in group_names
                )
                for name in names:
                    option_destinations[name] = inferred_dest
                    value_taking[name] = not is_store_true
                    if is_mode_group:
                        group_options.add(name)
                    if is_store_true and name != "json":
                        boolean_options.add(name)

            destinations = set(option_destinations.values())
            selected_value_options: set[str] = set()
            for node in scoped_nodes:
                if not isinstance(node, ast.Tuple) or len(node.elts) != 2:
                    continue
                label, selected = node.elts
                if (
                    not isinstance(label, ast.Constant)
                    or not isinstance(label.value, str)
                    or label.value not in option_destinations
                ):
                    continue
                referenced_destinations = {
                    item.attr for item in ast.walk(selected) if isinstance(item, ast.Attribute)
                }
                if referenced_destinations & destinations:
                    selected_value_options.add(label.value)

            actions = group_options | boolean_options | selected_value_options
            contexts = set(option_destinations) - actions
            action_values = {name: value_taking[name] for name in sorted(actions)}
            surfaces[(path.name, entrypoint_name)] = (action_values, contexts)
    return surfaces


def test_direct_gy_guard_persists_default_mode_without_changing_success_output(
    tmp_path: Path,
) -> None:
    """Catch a direct-entry timing-wrapper bypass for a successful no-flag guard."""

    timing_log = tmp_path / "timing.jsonl"
    result = _run_direct_guard(
        VALIDATION_ROOT / "check_layer3_gy_p0_coverage_audit.py",
        timing_log=timing_log,
    )

    assert result.returncode == 0
    assert result.stdout == "PASS\n"
    assert result.stderr == ""
    records = _records(timing_log)
    assert len(records) == 1
    assert records[0]["tool"] == "quality.validation.check_layer3_gy_p0_coverage_audit"
    assert records[0]["mode"] == "default"
    assert records[0]["status"] == "ok"
    assert records[0]["exit_code"] == 0


def test_direct_gy_guard_persists_json_output_without_inventing_action_mode(
    tmp_path: Path,
) -> None:
    """Catch a presentation-only JSON flag being recorded as an operational action."""

    timing_log = tmp_path / "timing.jsonl"
    result = _run_direct_guard(
        VALIDATION_ROOT / "check_layer3_gy_p0_coverage_audit.py",
        "--json",
        timing_log=timing_log,
    )

    assert result.returncode == 0
    assert json.loads(result.stdout)["status"] == "pass"
    records = _records(timing_log)
    assert len(records) == 1
    assert records[0]["mode"] == "default"
    assert records[0]["output_format"] == "json"
    assert records[0]["status"] == "ok"
    assert records[0]["exit_code"] == 0


def test_direct_gy_guard_persists_expected_nonzero_exception_result(tmp_path: Path) -> None:
    """Catch a wrapper that changes a direct guard's exception exit code or output."""

    timing_log = tmp_path / "timing.jsonl"
    missing_audit = tmp_path / "missing.json"
    result = _run_direct_guard(
        VALIDATION_ROOT / "check_layer3_gy_p0_coverage_audit.py",
        "--audit",
        str(missing_audit),
        timing_log=timing_log,
    )

    assert result.returncode == 1
    assert "FileNotFoundError" in result.stderr
    records = _records(timing_log)
    assert len(records) == 1
    assert records[0]["mode"] == "default"
    assert records[0]["status"] == "failed"
    assert records[0]["exit_code"] == 1


def _write_timed_cli_fixture(script_path: Path, main_body: str) -> None:
    """Write a subprocess fixture that uses the canonical actual-parser timing bridge."""

    body = textwrap.indent(textwrap.dedent(main_body).strip(), "    ")
    script_path.write_text(
        "import argparse\n"
        "import sys\n"
        "from pathlib import Path\n\n"
        "from tools.lib.timing import parse_args_for_timing, run_timed_entrypoint\n\n"
        "def main(argv: list[str]) -> int:\n"
        f"{body}\n\n"
        'if __name__ == "__main__":\n'
        "    raise SystemExit(\n"
        "        run_timed_entrypoint(main, script_path=__file__, argv=sys.argv[1:])\n"
        "    )\n",
        encoding="utf-8",
    )


def test_actual_parser_result_drives_mode_and_output_format(tmp_path: Path) -> None:
    """Use argparse's accepted namespace for both the operational mode and format."""

    script_path = tmp_path / "check_layer3_gy_fixture.py"
    _write_timed_cli_fixture(
        script_path,
        """
        parser = argparse.ArgumentParser()
        modes = parser.add_mutually_exclusive_group()
        modes.add_argument("--check", action="store_true")
        modes.add_argument("--write", action="store_true")
        parser.add_argument("--repo-root", type=Path)
        parser.add_argument("--output-format", choices=("text", "json"), default="text")
        args = parse_args_for_timing(
            parser,
            argv,
            mode_options=("--check", "--write"),
        )
        print(args.repo_root)
        print(sorted(vars(args)))
        return 0
        """,
    )
    timing_log = tmp_path / "timing.jsonl"

    result = _run_direct_guard(
        script_path,
        "--repo-root",
        "fixture-root",
        "--check",
        "--output-format=json",
        timing_log=timing_log,
    )

    assert result.returncode == 0
    assert result.stdout == "fixture-root\n['check', 'output_format', 'repo_root', 'write']\n"
    record = read_timing_records(timing_log)[0]
    assert record.mode == "check"
    assert record.output_format == "json"


def test_required_mode_group_failure_records_unknown(tmp_path: Path) -> None:
    """A failed required mutually exclusive group cannot be recorded as default."""

    script_path = tmp_path / "required_group_guard.py"
    _write_timed_cli_fixture(
        script_path,
        """
        parser = argparse.ArgumentParser()
        modes = parser.add_mutually_exclusive_group(required=True)
        modes.add_argument("--check", action="store_true")
        modes.add_argument("--write", action="store_true")
        parser.add_argument("--expected-source-freeze")
        parse_args_for_timing(
            parser,
            argv,
            mode_options=("--check", "--write"),
        )
        return 0
        """,
    )
    timing_log = tmp_path / "timing.jsonl"

    result = _run_direct_guard(
        script_path,
        "--expected-source-freeze",
        "unused-source-freeze.json",
        timing_log=timing_log,
    )

    assert result.returncode == 2
    assert "one of the arguments --check --write is required" in result.stderr
    record = read_timing_records(timing_log)[0]
    assert record.mode == "unknown"
    assert record.output_format == "unknown"
    assert record.exit_code == 2


@pytest.mark.parametrize(
    ("script_name", "argv"),
    [
        ("check_layer3_gy_confidence_ledger.py", ()),
        (
            "check_layer3_gy_epoch_chronology_contract.py",
            ("--expected-source-freeze", "unused-source-freeze.json"),
        ),
    ],
)
def test_real_required_gy_mode_groups_record_unknown_on_parse_failure(
    tmp_path: Path,
    script_name: str,
    argv: tuple[str, ...],
) -> None:
    """Exercise the two production parsers whose required mode group rejected wrappers."""

    timing_log = tmp_path / f"{script_name}.jsonl"
    result = _run_direct_guard(
        VALIDATION_ROOT / script_name,
        *argv,
        timing_log=timing_log,
    )

    assert result.returncode == 2
    assert "one of the arguments" in result.stderr
    record = read_timing_records(timing_log)[0]
    assert record.mode == "unknown"
    assert record.exit_code == 2


def test_dead_branch_parser_marker_does_not_classify_an_unregistered_mode(
    tmp_path: Path,
) -> None:
    """The runtime parser, not a source marker, decides whether the mode exists."""

    script_path = tmp_path / "dead_branch_guard.py"
    _write_timed_cli_fixture(
        script_path,
        """
        parser = argparse.ArgumentParser()
        if False:
            parser.add_argument("--check", action="store_true")
        parse_args_for_timing(parser, argv, mode_options=("--check",))
        return 0
        """,
    )
    timing_log = tmp_path / "timing.jsonl"

    result = _run_direct_guard(script_path, "--check", timing_log=timing_log)

    assert result.returncode == 2
    assert "unrecognized arguments: --check" in result.stderr
    record = read_timing_records(timing_log)[0]
    assert record.mode == "unknown"
    assert record.exit_code == 2


@pytest.mark.parametrize(
    ("option", "mode_options"),
    [
        ("--candidate-dir", ("--candidate-dir",)),
        ("--accept-stage1-n4-journal", ("--accept-stage1-n4-journal",)),
    ],
)
def test_value_taking_modes_use_the_actual_path_action(
    tmp_path: Path,
    option: str,
    mode_options: tuple[str, ...],
) -> None:
    """Value-taking mode labels come from a parsed Action, not a destination prefix."""

    script_path = tmp_path / "path_mode_guard.py"
    options = ", ".join(repr(value) for value in mode_options)
    if len(mode_options) == 1:
        options += ","
    _write_timed_cli_fixture(
        script_path,
        f"""
        parser = argparse.ArgumentParser()
        parser.add_argument({option!r}, type=Path)
        args = parse_args_for_timing(parser, argv, mode_options=({options}))
        print(args.{option.removeprefix("--").replace("-", "_")})
        return 0
        """,
    )
    value = tmp_path / "candidate.json"
    timing_log = tmp_path / "timing.jsonl"

    result = _run_direct_guard(script_path, option, str(value), timing_log=timing_log)

    assert result.returncode == 0
    assert result.stdout == f"{value}\n"
    record = read_timing_records(timing_log)[0]
    assert record.mode == option.removeprefix("--")


def test_context_option_is_default_and_abbreviation_uses_argparse_result(
    tmp_path: Path,
) -> None:
    """Context values stay default while valid argparse abbreviations map to declared modes."""

    script_path = tmp_path / "context_mode_guard.py"
    _write_timed_cli_fixture(
        script_path,
        """
        parser = argparse.ArgumentParser()
        parser.add_argument("--check", action="store_true")
        parser.add_argument("--repo-root")
        args = parse_args_for_timing(parser, argv, mode_options=("--check",))
        print(args.repo_root)
        return 0
        """,
    )
    context_log = tmp_path / "context.jsonl"
    context_result = _run_direct_guard(
        script_path,
        "--repo-root",
        "some-root",
        timing_log=context_log,
    )
    assert context_result.returncode == 0
    assert read_timing_records(context_log)[0].mode == "default"

    abbreviated_log = tmp_path / "abbreviated.jsonl"
    abbreviated_result = _run_direct_guard(
        script_path,
        "--chec",
        timing_log=abbreviated_log,
    )
    assert abbreviated_result.returncode == 0
    assert read_timing_records(abbreviated_log)[0].mode == "check"


def test_non_neutral_mode_default_stays_unknown_without_changing_parse_result(
    tmp_path: Path,
) -> None:
    """A counterfactual true default is not mistaken for a user-selected action."""

    script_path = tmp_path / "non_neutral_guard.py"
    _write_timed_cli_fixture(
        script_path,
        """
        parser = argparse.ArgumentParser()
        parser.add_argument("--check", action="store_true", default=True)
        args = parse_args_for_timing(parser, argv, mode_options=("--check",))
        print(args.check)
        return 0
        """,
    )
    timing_log = tmp_path / "timing.jsonl"

    result = _run_direct_guard(script_path, timing_log=timing_log)

    assert result.returncode == 0
    assert result.stdout == "True\n"
    assert read_timing_records(timing_log)[0].mode == "unknown"


def test_repeated_parse_and_repeated_mode_occurrences_are_unknown(tmp_path: Path) -> None:
    """One direct entrypoint may contribute a label only from one unambiguous parse."""

    repeated_parse = tmp_path / "repeated_parse_guard.py"
    _write_timed_cli_fixture(
        repeated_parse,
        """
        parser = argparse.ArgumentParser()
        parser.add_argument("--check", action="store_true")
        args = parse_args_for_timing(parser, argv, mode_options=("--check",))
        parse_args_for_timing(parser, [], mode_options=("--check",))
        return 0 if args.check else 0
        """,
    )
    repeated_log = tmp_path / "repeated-parse.jsonl"
    repeated_result = _run_direct_guard(
        repeated_parse,
        "--check",
        timing_log=repeated_log,
    )
    assert repeated_result.returncode == 0
    assert read_timing_records(repeated_log)[0].mode == "unknown"

    repeated_option = tmp_path / "repeated_option_guard.py"
    _write_timed_cli_fixture(
        repeated_option,
        """
        parser = argparse.ArgumentParser()
        parser.add_argument("--check", action="store_true")
        args = parse_args_for_timing(parser, argv, mode_options=("--check",))
        return 0 if args.check else 1
        """,
    )
    option_log = tmp_path / "repeated-option.jsonl"
    option_result = _run_direct_guard(
        repeated_option,
        "--check",
        "--check",
        timing_log=option_log,
    )
    assert option_result.returncode == 0
    assert read_timing_records(option_log)[0].mode == "unknown"


def test_multiple_selected_actions_are_unknown(tmp_path: Path) -> None:
    """A permissive parser with two selected modes has no unique timing lane."""

    script_path = tmp_path / "multiple_modes_guard.py"
    _write_timed_cli_fixture(
        script_path,
        """
        parser = argparse.ArgumentParser()
        parser.add_argument("--check", action="store_true")
        parser.add_argument("--write", action="store_true")
        args = parse_args_for_timing(
            parser,
            argv,
            mode_options=("--check", "--write"),
        )
        return 0 if args.check and args.write else 1
        """,
    )
    timing_log = tmp_path / "multiple-modes.jsonl"

    result = _run_direct_guard(
        script_path,
        "--check",
        "--write",
        timing_log=timing_log,
    )

    assert result.returncode == 0
    assert read_timing_records(timing_log)[0].mode == "unknown"


def test_unsupported_action_and_parser_default_override_stay_unknown(
    tmp_path: Path,
) -> None:
    """Custom actions and parser-level counterfactual defaults are not guessed."""

    custom_action = tmp_path / "custom_action_guard.py"
    _write_timed_cli_fixture(
        custom_action,
        """
        class CustomAction(argparse.Action):
            def __call__(self, parser, namespace, values, option_string=None):
                setattr(namespace, self.dest, True)

        parser = argparse.ArgumentParser()
        parser.add_argument("--check", action=CustomAction, nargs=0, default=False)
        args = parse_args_for_timing(parser, argv, mode_options=("--check",))
        return 0 if args.check else 1
        """,
    )
    custom_log = tmp_path / "custom-action.jsonl"
    custom_result = _run_direct_guard(custom_action, "--check", timing_log=custom_log)
    assert custom_result.returncode == 0
    assert read_timing_records(custom_log)[0].mode == "unknown"

    mutated_default = tmp_path / "mutated_parser_default_guard.py"
    _write_timed_cli_fixture(
        mutated_default,
        """
        parser = argparse.ArgumentParser()
        parser.add_argument("--check", action="store_true")
        parser.set_defaults(check=True)
        args = parse_args_for_timing(parser, argv, mode_options=("--check",))
        return 0 if args.check else 1
        """,
    )
    default_log = tmp_path / "mutated-default.jsonl"
    default_result = _run_direct_guard(mutated_default, timing_log=default_log)
    assert default_result.returncode == 0
    assert read_timing_records(default_log)[0].mode == "unknown"


def test_uninstrumented_or_changed_parse_input_is_unknown(tmp_path: Path) -> None:
    """Only the canonical helper can bind the actual parse to the timed argv."""

    uninstrumented = tmp_path / "uninstrumented_guard.py"
    _write_timed_cli_fixture(
        uninstrumented,
        """
        parser = argparse.ArgumentParser()
        parser.add_argument("--check", action="store_true")
        args = parser.parse_args(argv)
        return 0 if args.check else 0
        """,
    )
    uninstrumented_log = tmp_path / "uninstrumented.jsonl"
    uninstrumented_result = _run_direct_guard(
        uninstrumented,
        "--check",
        timing_log=uninstrumented_log,
    )
    assert uninstrumented_result.returncode == 0
    assert read_timing_records(uninstrumented_log)[0].mode == "unknown"

    changed_input = tmp_path / "changed_input_guard.py"
    _write_timed_cli_fixture(
        changed_input,
        """
        parser = argparse.ArgumentParser()
        parser.add_argument("--check", action="store_true")
        argv.append("--check")
        args = parse_args_for_timing(parser, argv, mode_options=("--check",))
        return 0 if args.check else 1
        """,
    )
    changed_log = tmp_path / "changed-input.jsonl"
    changed_result = _run_direct_guard(changed_input, timing_log=changed_log)
    assert changed_result.returncode == 0
    assert read_timing_records(changed_log)[0].mode == "unknown"


def test_dead_helper_call_does_not_classify_a_direct_runtime_parse(tmp_path: Path) -> None:
    """A source-present helper call must execute before its timing label is trusted."""

    script_path = tmp_path / "dead_helper_call_guard.py"
    _write_timed_cli_fixture(
        script_path,
        """
        parser = argparse.ArgumentParser()
        parser.add_argument("--check", action="store_true")
        if False:
            parse_args_for_timing(parser, argv, mode_options=("--check",))
        args = parser.parse_args(argv)
        print(args.check)
        return 0
        """,
    )
    timing_log = tmp_path / "dead-helper-call.jsonl"

    result = _run_direct_guard(script_path, "--check", timing_log=timing_log)

    assert result.returncode == 0
    assert result.stdout == "True\n"
    assert read_timing_records(timing_log)[0].mode == "unknown"


def test_mode_contract_is_wired_to_the_complete_current_gy_option_census() -> None:
    """Every current operational option has a per-parser role and actual parse bridge."""

    surfaces = _direct_cli_options()
    assert len({script for script, _entrypoint in surfaces}) == 42
    assert len(surfaces) == 43
    assert sum(len(actions) for actions, _contexts in surfaces.values()) == 137
    assert sum(len(contexts) for _actions, contexts in surfaces.values()) == 119

    actions_by_script: dict[str, set[str]] = {}
    for (script, _entrypoint), (action_options, _contexts) in surfaces.items():
        actions_by_script.setdefault(script, set()).update(action_options)
    assert sum(len(options) for options in actions_by_script.values()) == 135

    replay_script = "check_layer3_gy_promotion_contract.py"
    replay_main = surfaces[(replay_script, "main")]
    replay_registered = surfaces[(replay_script, "source_replay_check_main")]
    assert "current-output" not in replay_main[0]
    assert replay_registered == (
        {"check": False, "current-output": True, "write": False},
        set(),
    )

    for (script, entrypoint_name), (action_options, _contexts) in surfaces.items():
        source_path = VALIDATION_ROOT / script
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(source_path))
        imports = {
            imported.asname or imported.name
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.module == "tools.lib.timing"
            for imported in node.names
            if imported.name == "parse_args_for_timing"
        }
        assert imports == {"parse_args_for_timing"}, (script, entrypoint_name)
        entrypoint = next(
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == entrypoint_name
        )
        helper_calls = [
            node
            for node in ast.walk(entrypoint)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "parse_args_for_timing"
        ]
        assert len(helper_calls) == 1, (script, entrypoint_name)
        option_keywords = [
            keyword.value for keyword in helper_calls[0].keywords if keyword.arg == "mode_options"
        ]
        assert len(option_keywords) == 1 and isinstance(option_keywords[0], ast.Tuple), (
            script,
            entrypoint_name,
        )
        actual = tuple(
            element.value
            for element in option_keywords[0].elts
            if isinstance(element, ast.Constant) and isinstance(element.value, str)
        )
        expected = tuple(f"--{option}" for option in sorted(action_options))
        assert len(actual) == len(expected) and set(actual) == set(expected), (
            script,
            entrypoint_name,
        )
        direct_parse_calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"parse_args", "parse_known_args"}
        ]
        assert direct_parse_calls == [], script


def test_authority_main_delegation_includes_slow_module_initialization(tmp_path: Path) -> None:
    """Catch a delegated timer that starts only after the validator module has imported."""

    script_path = tmp_path / "slow_guard.py"
    script_path.write_text(
        textwrap.dedent(
            """\
            from __future__ import annotations
            from time import perf_counter as _timing_perf_counter
            _TIMING_STARTED_AT = _timing_perf_counter()

            import time
            time.sleep(0.2)
            from tools.lib.timing import run_timed_entrypoint

            def main(argv: list[str]) -> int:
                return 0

            def authority_main(argv: list[str]) -> int:
                return run_timed_entrypoint(
                    main,
                    script_path=__file__,
                    argv=argv,
                    started_perf_counter=_TIMING_STARTED_AT,
                )

            if __name__ == "__main__":
                import sys
                raise SystemExit(authority_main(sys.argv[1:]))
            """
        ),
        encoding="utf-8",
    )
    timing_log = tmp_path / "timing.jsonl"

    result = _run_direct_guard(script_path, timing_log=timing_log)

    assert result.returncode == 0
    records = _records(timing_log)
    assert len(records) == 1
    assert float(records[0]["duration_ms"]) >= 190.0


def test_every_direct_gy_guard_satisfies_exact_timing_entry_contract() -> None:
    """Catch any sibling guard that weakens the shared direct-entry timing chokepoint."""

    guard_paths = sorted(VALIDATION_ROOT.glob("check_layer3_gy_*.py"))
    violations = {
        path.name: findings
        for path in guard_paths
        if (findings := _direct_timing_contract_violations(path.read_text(encoding="utf-8")))
    }

    assert guard_paths
    assert violations == {}


def test_authority_main_delegation_is_bound_to_the_real_timing_wrapper() -> None:
    """Recognize only a returned timer call reached through the direct guard."""

    source = textwrap.dedent(
        """\
        from __future__ import annotations
        from time import perf_counter as _timing_perf_counter
        _TIMING_STARTED_AT = _timing_perf_counter()
        from tools.lib.timing import run_timed_entrypoint

        def main(argv: list[str]) -> int:
            return 0

        def authority_main(argv: list[str]) -> int:
            return run_timed_entrypoint(
                main,
                script_path=__file__,
                argv=argv,
                started_perf_counter=_TIMING_STARTED_AT,
            )

        if __name__ == "__main__":
            import sys
            raise SystemExit(authority_main(sys.argv[1:]))
        """
    )
    assert _direct_timing_contract_violations(source) == []

    async_authority = source.replace("def authority_main(", "async def authority_main(", 1)
    assert "authority_main_must_be_synchronous" in _direct_timing_contract_violations(
        async_authority
    )

    generator_authority = source.replace(
        "def authority_main(argv: list[str]) -> int:",
        "def authority_main(argv: list[str]) -> int:\n    if False:\n        yield None",
        1,
    )
    assert generator_authority != source
    assert "authority_main_must_not_be_generator" in (
        _direct_timing_contract_violations(generator_authority)
    )

    wrong_owner = source.replace(
        "        main,\n",
        "        unrelated,\n",
        1,
    )
    assert "wrapper_does_not_receive_real_main" in _direct_timing_contract_violations(wrong_owner)

    argv_bypass = source.replace("argv=argv", "argv=[]", 1)
    assert "wrapper_does_not_receive_real_argv" in _direct_timing_contract_violations(argv_bypass)

    discarded_result = source.replace(
        "    return run_timed_entrypoint(",
        "    run_timed_entrypoint(",
        1,
    )
    assert "authority_main_does_not_return_wrapper_result" in (
        _direct_timing_contract_violations(discarded_result)
    )

    guard_bypass = source.replace(
        "    raise SystemExit(authority_main(sys.argv[1:]))",
        "    if False:\n        raise SystemExit(authority_main(sys.argv[1:]))\n"
        "    raise SystemExit(main(sys.argv[1:]))",
        1,
    )
    assert "main_guard_not_exact_wrapper_exit" in _direct_timing_contract_violations(guard_bypass)


@pytest.mark.parametrize(
    ("mutation", "expected_violation"),
    [
        ("wrong_callable", "wrapper_does_not_receive_real_main"),
        ("wrong_argv", "wrapper_does_not_receive_real_argv"),
        ("wrong_script_path", "wrapper_does_not_receive_real_script_path"),
        ("discarded_result", "wrapper_result_not_raised_through_system_exit"),
        ("missing_marker_argument", "wrapper_does_not_receive_early_timing_marker"),
        ("marker_only", "wrapper_call_count"),
        ("dead_wrapper_bypass", "main_guard_not_exact_wrapper_exit"),
    ],
)
def test_direct_timing_contract_rejects_semantically_inert_mutations(
    mutation: str, expected_violation: str
) -> None:
    """Catch a form-only census that accepts a no-op or miswired wrapper call."""

    valid = textwrap.dedent(
        """\
        from __future__ import annotations
        from time import perf_counter as _timing_perf_counter
        _TIMING_STARTED_AT = _timing_perf_counter()

        import sys
        from tools.lib.timing import run_timed_entrypoint

        def main(argv: list[str]) -> int:
            return 0

        def other(argv: list[str]) -> int:
            return 0

        if __name__ == "__main__":
            raise SystemExit(
                run_timed_entrypoint(
                    main,
                    script_path=__file__,
                    argv=sys.argv[1:],
                    started_perf_counter=_TIMING_STARTED_AT,
                )
            )
        """
    )
    replacements = {
        "wrong_callable": ("            main,", "            other,"),
        "wrong_argv": ("argv=sys.argv[1:]", "argv=[]"),
        "wrong_script_path": ("script_path=__file__", "script_path='fake.py'"),
        "discarded_result": (
            "    raise SystemExit(\n        run_timed_entrypoint(\n            main,\n            script_path=__file__,\n            argv=sys.argv[1:],\n            started_perf_counter=_TIMING_STARTED_AT,\n        )\n    )",
            "    run_timed_entrypoint(\n        main,\n        script_path=__file__,\n        argv=sys.argv[1:],\n        started_perf_counter=_TIMING_STARTED_AT,\n    )",
        ),
        "missing_marker_argument": (
            "            started_perf_counter=_TIMING_STARTED_AT,\n",
            "",
        ),
        "marker_only": (
            "    raise SystemExit(\n        run_timed_entrypoint(\n            main,\n            script_path=__file__,\n            argv=sys.argv[1:],\n            started_perf_counter=_TIMING_STARTED_AT,\n        )\n    )",
            "    raise SystemExit(main(sys.argv[1:]))",
        ),
        "dead_wrapper_bypass": (
            "    raise SystemExit(\n        run_timed_entrypoint(\n            main,\n            script_path=__file__,\n            argv=sys.argv[1:],\n            started_perf_counter=_TIMING_STARTED_AT,\n        )\n    )",
            "    if False:\n        raise SystemExit(\n            run_timed_entrypoint(\n                main,\n                script_path=__file__,\n                argv=sys.argv[1:],\n                started_perf_counter=_TIMING_STARTED_AT,\n            )\n        )\n    raise SystemExit(main(sys.argv[1:]))",
        ),
    }
    old, new = replacements[mutation]
    mutated = valid.replace(old, new)
    assert mutated != valid

    assert _direct_timing_contract_violations(valid) == []
    assert expected_violation in _direct_timing_contract_violations(mutated)


def test_timing_summary_keeps_all_modes_in_one_tool_denominator() -> None:
    """Catch summaries that redefine a tool's counts and percentiles by splitting its modes."""

    summaries = summarize_timing_records(
        [
            ToolRunRecord(
                tool="quality.validation.example",
                category="quality",
                output_format="text",
                status="ok",
                preflight_status="ok",
                started_at="2026-08-02T10:00:00+00:00",
                duration_ms=100.0,
                exit_code=0,
                mode="check",
            ),
            ToolRunRecord(
                tool="quality.validation.example",
                category="quality",
                output_format="text",
                status="failed",
                preflight_status="ok",
                started_at="2026-08-02T10:01:00+00:00",
                duration_ms=300.0,
                exit_code=1,
                mode="write",
            ),
        ],
        budgets_ms={"quality.validation.example": 250.0},
    )

    assert len(summaries) == 1
    summary = summaries[0]
    assert summary.runs == 2
    assert summary.failures == 1
    assert summary.average_duration_ms == 200.0
    assert summary.p95_duration_ms == 300.0
    assert summary.over_budget_runs == 1
    assert summary.latest_mode == "write"


def test_percentile_uses_nearest_rank_for_twelve_samples() -> None:
    """Catch interpolated or rounded-index p95 selecting rank 11 instead of rank 12."""

    assert percentile_ms([float(value) for value in range(1, 13)], 0.95) == 12.0


def test_concurrent_timing_writers_retain_every_unique_record(tmp_path: Path) -> None:
    """Catch unlocked timing-log read/modify/replace cycles that lose sibling records."""

    timing_log = tmp_path / "timing.jsonl"
    start_gate = tmp_path / "start"
    worker_count = 32
    worker = textwrap.dedent(
        """\
        import os
        import sys
        import time
        from pathlib import Path
        from tools.lib.timing import ToolRunRecord, append_timing_record

        timing_log = Path(sys.argv[1])
        start_gate = Path(sys.argv[2])
        worker_id = sys.argv[3]
        while not start_gate.exists():
            time.sleep(0.001)
        append_timing_record(
            timing_log,
            ToolRunRecord(
                tool=f"tests.concurrent.{worker_id}",
                category="tests",
                output_format="text",
                status="ok",
                preflight_status="ok",
                started_at=f"2026-08-03T00:00:{int(worker_id):02d}+00:00",
                duration_ms=float(worker_id),
                exit_code=0,
            ),
        )
        """
    )
    environment = os.environ.copy()
    environment["POLISYOS_TOOLS_TIMING_RETENTION"] = str(worker_count)
    processes = [
        subprocess.Popen(  # noqa: S603 - trusted local interpreter concurrency fixture.
            [sys.executable, "-c", worker, str(timing_log), str(start_gate), str(worker_id)],
            cwd=REPO_ROOT,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for worker_id in range(worker_count)
    ]
    start_gate.touch()
    results = [process.communicate(timeout=30) for process in processes]

    assert [process.returncode for process in processes] == [0] * worker_count, results
    records = _records(timing_log)
    assert len(records) == worker_count
    assert {record["tool"] for record in records} == {
        f"tests.concurrent.{worker_id}" for worker_id in range(worker_count)
    }


def test_timing_retention_one_keeps_only_the_latest_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catch the ``-0`` slice retaining the entire log at the minimum limit."""

    timing_log = tmp_path / "timing.jsonl"
    monkeypatch.setenv("POLISYOS_TOOLS_TIMING_RETENTION", "1")
    for index in range(3):
        append_timing_record(
            timing_log,
            ToolRunRecord(
                tool=f"tests.retention.{index}",
                category="tests",
                output_format="text",
                status="ok",
                preflight_status="ok",
                started_at=f"2026-08-03T00:00:0{index}+00:00",
                duration_ms=float(index),
                exit_code=0,
            ),
        )

    records = read_timing_records(timing_log)
    assert [record.tool for record in records] == ["tests.retention.2"]


def test_read_timing_records_rejects_incomplete_or_nonfinite_receipts(tmp_path: Path) -> None:
    """Catch malformed raw telemetry acquiring defaults that could mint a budget."""

    timing_log = tmp_path / "timing.jsonl"
    valid = {
        "tool": "tests.valid",
        "category": "tests",
        "output_format": "text",
        "status": "ok",
        "preflight_status": "ok",
        "started_at": "2026-08-11T00:00:00+00:00",
        "duration_ms": 100.0,
        "exit_code": 0,
        "mode": "write",
    }
    malformed = [
        {key: value for key, value in valid.items() if key != "exit_code"},
        {key: value for key, value in valid.items() if key != "duration_ms"},
        {**valid, "tool": ""},
        {**valid, "mode": ""},
        {**valid, "started_at": ""},
        {**valid, "duration_ms": float("nan")},
        {**valid, "duration_ms": float("inf")},
        {**valid, "duration_ms": -1.0},
        {**valid, "exit_code": True},
        {**valid, "regime": "invented"},
    ]
    timing_log.write_text(
        "".join(json.dumps(payload) + "\n" for payload in [*malformed, valid]),
        encoding="utf-8",
    )

    records = read_timing_records(timing_log)

    assert [record.tool for record in records] == ["tests.valid"]
    assert records[0].regime == "unknown"


def test_timing_budget_catalog_rejects_p95_drift_from_literal_samples(tmp_path: Path) -> None:
    """Catch a catalog that asserts a p95 rather than deriving it from its samples."""

    catalog_path = tmp_path / "timing_budgets.json"
    catalog_path.write_text(
        json.dumps(
            {
                "lanes": [
                    {
                        "timing_key": "tests.example:default",
                        "tool": "tests.example",
                        "mode": "default",
                        "command": "pytest tests/example.py",
                        "samples_ms": [100.0, 200.0],
                        "measured_p95_ms": 100.0,
                        "recommended_timeout_ms": 200.0,
                        "source_refs": ["docs/receipt.md:1"],
                        "sample_admission_predicate": "manual_journal_excerpt:v1",
                        "regime": "serialized",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="measured_p95_ms"):
        load_timing_budget_catalog(catalog_path)


def test_committed_timing_budget_samples_are_bound_to_cited_excerpts() -> None:
    """Catch a literal sample whose cited repository lines do not contain that duration."""

    payload = json.loads(TIMING_BUDGET_CATALOG.read_text(encoding="utf-8"))

    assert _catalog_evidence_violations(payload) == []


@pytest.mark.parametrize("category", ["quality", "external"])
def test_timing_budget_evidence_binds_preserved_raw_tool_run_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, category: str
) -> None:
    """Admit only an exact healthy ToolRunRecord preserved in a JSONL evidence wrapper."""

    evidence_path = (
        tmp_path
        / "docs"
        / "superpowers"
        / "timing-evidence"
        / "2026-08-27-gy-n12-epoch-corrupt-field-drift.jsonl"
    )
    evidence_path.parent.mkdir(parents=True)
    tool_record = {
        "tool": "quality.validation.check_layer3_gy_epoch_chronology_contract",
        "category": category,
        "output_format": "json",
        "status": "ok",
        "preflight_status": "ok",
        "started_at": "2026-08-27T00:00:00+00:00",
        "duration_ms": 321.5,
        "exit_code": 0,
        "mode": "corrupt-field-drift-check",
        "regime": "serialized",
    }
    raw = json.dumps(tool_record, separators=(",", ":"))
    evidence_path.write_text(
        json.dumps(
            {
                "salvaged_at": "2026-08-27T00:00:01+00:00",
                "source_path": ".polisyos-tools/unbound-writes-epoch-timing/"
                "gy-n12-epoch-corrupt-field-drift.jsonl",
                "source_line": 17,
                "raw": raw,
            },
            separators=(",", ":"),
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "REPO_ROOT", tmp_path)
    payload = {
        "lanes": [
            {
                "timing_key": "quality.validation.check_layer3_gy_epoch_chronology_contract:"
                "corrupt-field-drift-check",
                "tool": tool_record["tool"],
                "mode": tool_record["mode"],
                "command": ".venv/bin/python tools/quality/validation/"
                "check_layer3_gy_epoch_chronology_contract.py "
                "--corrupt-field-drift-check --expected-source-freeze "
                "0123456789abcdef0123456789abcdef01234567 --output-format json",
                "samples_ms": [tool_record["duration_ms"]],
                "measured_p95_ms": tool_record["duration_ms"],
                "recommended_timeout_ms": 2 * tool_record["duration_ms"],
                "source_refs": [
                    "docs/superpowers/timing-evidence/"
                    "2026-08-27-gy-n12-epoch-corrupt-field-drift.jsonl:1"
                ],
                "sample_admission_predicate": "declared_healthy_terminal:v1",
                "regime": "serialized",
            }
        ]
    }

    assert _catalog_evidence_violations(payload) == []

    for field, invalid_value in {
        "tool": "quality.validation.other",
        "mode": "check",
        "regime": "contended",
    }.items():
        bad_record = {**tool_record, field: invalid_value}
        evidence_path.write_text(
            json.dumps(
                {
                    "salvaged_at": "2026-08-27T00:00:01+00:00",
                    "source_path": ".polisyos-tools/unbound-writes-epoch-timing/"
                    "gy-n12-epoch-corrupt-field-drift.jsonl",
                    "source_line": 17,
                    "raw": json.dumps(bad_record, separators=(",", ":")),
                },
                separators=(",", ":"),
            )
            + "\n",
            encoding="utf-8",
        )

        assert (
            "quality.validation.check_layer3_gy_epoch_chronology_contract:"
            f"corrupt-field-drift-check:uncited_tool_run_record:{field}"
        ) in _catalog_evidence_violations(copy.deepcopy(payload))

    for field, invalid_value, reason in (
        ("exit_code", 1, "terminal_not_declared_healthy"),
        ("preflight_status", "quarantined", "preflight_quarantined"),
    ):
        bad_record = {**tool_record, field: invalid_value}
        evidence_path.write_text(
            json.dumps(
                {
                    "salvaged_at": "2026-08-27T00:00:01+00:00",
                    "source_path": ".polisyos-tools/unbound-writes-epoch-timing/"
                    "gy-n12-epoch-corrupt-field-drift.jsonl",
                    "source_line": 17,
                    "raw": json.dumps(bad_record, separators=(",", ":")),
                },
                separators=(",", ":"),
            )
            + "\n",
            encoding="utf-8",
        )

        assert (
            "quality.validation.check_layer3_gy_epoch_chronology_contract:"
            f"corrupt-field-drift-check:uncited_tool_run_record:admission:{reason}"
        ) in _catalog_evidence_violations(copy.deepcopy(payload))


def test_timing_budget_evidence_admits_declared_opposite_polarity_tool_run_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Admit an exit-1 receipt when the emitting tool declares exit 1 healthy."""

    tool = "quality.validation.check_layer3_gy_depth_n_universality_contract"
    mode = "corrupt-field-drift-check"
    evidence_path = tmp_path / "docs" / "superpowers" / "timing-evidence" / "depth-n.jsonl"
    evidence_path.parent.mkdir(parents=True)
    raw = json.dumps(
        {
            "tool": tool,
            "category": "quality",
            "output_format": "json",
            "status": "failed",
            "preflight_status": "ok",
            "started_at": "2026-08-27T00:00:00+00:00",
            "duration_ms": 321.5,
            "exit_code": 1,
            "mode": mode,
            "regime": "serialized",
        },
        separators=(",", ":"),
    )
    evidence_path.write_text(
        json.dumps(
            {
                "salvaged_at": "2026-08-27T00:00:01+00:00",
                "source_path": ".polisyos-tools/unbound-writes-epoch-timing/depth-n.jsonl",
                "source_line": 31,
                "raw": raw,
            },
            separators=(",", ":"),
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "REPO_ROOT", tmp_path)
    payload = {
        "lanes": [
            {
                "timing_key": f"{tool}:{mode}",
                "tool": tool,
                "mode": mode,
                "command": ".venv/bin/python tools/quality/validation/"
                "check_layer3_gy_depth_n_universality_contract.py "
                "--corrupt-field-drift-check --output-format json",
                "samples_ms": [321.5],
                "measured_p95_ms": 321.5,
                "recommended_timeout_ms": 643.0,
                "source_refs": ["docs/superpowers/timing-evidence/depth-n.jsonl:1"],
                "sample_admission_predicate": "declared_healthy_terminal:v1",
                "regime": "serialized",
            }
        ]
    }

    assert _catalog_evidence_violations(payload) == []


@pytest.mark.parametrize(
    ("wrapper_update", "record_update", "field"),
    [
        ({"salvaged_at": True}, {}, "salvaged_at"),
        ({"salvaged_at": ""}, {}, "salvaged_at"),
        ({"salvaged_at": "not-a-timestamp"}, {}, "salvaged_at"),
        ({"source_path": "../outside.jsonl"}, {}, "source_path"),
        ({"source_path": ""}, {}, "source_path"),
        ({"source_path": "/tmp/outside.jsonl"}, {}, "source_path"),
        ({"source_line": True}, {}, "source_line"),
        ({"source_line": 0}, {}, "source_line"),
        ({"raw": True}, {}, "raw"),
        ({"raw": ""}, {}, "raw"),
        ({"unexpected": None}, {}, "wrapper_fields"),
        ({}, {"duration_ms": True}, "shape"),
        ({}, {"exit_code": True}, "shape"),
        ({}, {"started_at": "not-a-timestamp"}, "shape"),
        ({}, {"regime": "impossible"}, "shape"),
        ({}, {"status": ""}, "shape"),
        ({}, {"category": "other"}, "category"),
    ],
)
def test_timing_budget_evidence_rejects_malformed_preserved_raw_tool_run_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wrapper_update: dict[str, object],
    record_update: dict[str, object],
    field: str,
) -> None:
    """Reject malformed wrapper metadata and malformed ToolRunRecord scalar fields."""

    tool = "quality.validation.check_layer3_gy_epoch_chronology_contract"
    mode = "corrupt-field-drift-check"
    record = {
        "tool": tool,
        "category": "quality",
        "output_format": "json",
        "status": "ok",
        "preflight_status": "ok",
        "started_at": "2026-08-27T00:00:00+00:00",
        "duration_ms": 321.5,
        "exit_code": 0,
        "mode": mode,
        "regime": "serialized",
    }
    entry: dict[str, object] = {
        "salvaged_at": "2026-08-27T00:00:01+00:00",
        "source_path": ".polisyos-tools/unbound-writes-epoch-timing/epoch.jsonl",
        "source_line": 17,
        "raw": json.dumps({**record, **record_update}, separators=(",", ":")),
    }
    entry.update(wrapper_update)
    evidence_path = tmp_path / "docs" / "superpowers" / "timing-evidence" / "epoch.jsonl"
    evidence_path.parent.mkdir(parents=True)
    evidence_path.write_text(json.dumps(entry, separators=(",", ":")) + "\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "REPO_ROOT", tmp_path)
    payload = {
        "lanes": [
            {
                "timing_key": f"{tool}:{mode}",
                "tool": tool,
                "mode": mode,
                "command": ".venv/bin/python tools/quality/validation/"
                "check_layer3_gy_epoch_chronology_contract.py "
                "--corrupt-field-drift-check --output-format json",
                "samples_ms": [321.5],
                "measured_p95_ms": 321.5,
                "recommended_timeout_ms": 643.0,
                "source_refs": ["docs/superpowers/timing-evidence/epoch.jsonl:1"],
                "sample_admission_predicate": "declared_healthy_terminal:v1",
                "regime": "serialized",
            }
        ]
    }

    assert f"{tool}:{mode}:uncited_tool_run_record:{field}" in _catalog_evidence_violations(payload)


def test_epoch_corrupt_field_drift_catalog_lane_binds_healthy_wall_receipt() -> None:
    """Require the future serialized epoch lane to bind its exact preserved wall receipt."""

    key = "quality.validation.check_layer3_gy_epoch_chronology_contract:corrupt-field-drift-check"
    lanes = [lane for lane in load_timing_budget_catalog() if lane.timing_key == key]

    assert len(lanes) == 1
    lane = lanes[0]
    evidence_path = Path(
        "docs/superpowers/timing-evidence/2026-08-27-gy-n12-epoch-corrupt-field-drift.jsonl"
    )
    assert lane.source_refs == (f"{evidence_path}:1",)
    evidence_lines = evidence_path.read_text(encoding="utf-8").splitlines()
    assert len(evidence_lines) == 1
    entry = json.loads(evidence_lines[0])
    assert set(entry) == {"salvaged_at", "source_path", "source_line", "raw"}
    assert entry["source_line"] == 1
    raw = json.loads(entry["raw"])

    assert raw["tool"] == lane.tool
    assert raw["mode"] == lane.mode == "corrupt-field-drift-check"
    assert raw["regime"] == lane.regime == "serialized"
    assert raw["category"] == "quality"
    assert raw["output_format"] == "json"
    assert raw["exit_code"] == 0
    assert raw["status"] == "ok"
    assert raw["preflight_status"] == "ok"
    assert not ({"user", "sys", "cpu_seconds"} & raw.keys())
    assert lane.samples_ms == (raw["duration_ms"],)
    assert lane.measured_p95_ms == raw["duration_ms"]
    assert lane.recommended_timeout_ms == 2 * raw["duration_ms"]
    assert lane.budget_basis == "max_observed"
    assert lane.ceiling_is_declared is False


def test_timing_budget_evidence_rejects_a_line_shifted_receipt() -> None:
    """Catch a no-sample lane whose preserved nonreceipt no longer resolves."""

    payload = json.loads(TIMING_BUDGET_CATALOG.read_text(encoding="utf-8"))
    shifted = copy.deepcopy(payload)
    lanes = shifted["lanes"]
    assert isinstance(lanes, list)
    atlas = next(
        lane
        for lane in lanes
        if isinstance(lane, dict) and lane.get("timing_key") == "atlas.python-governance:default"
    )
    shifted_ref = "docs/superpowers/timing-evidence/2026-09-01-atlas-python-governance.jsonl:2"
    atlas["source_refs"] = [shifted_ref]

    assert (
        f"atlas.python-governance:default:invalid_source_range:{shifted_ref}"
        in _catalog_evidence_violations(shifted)
    )


def test_timing_budget_evidence_binds_failed_pytest_execution_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Consume argv, node map, identity, and timing bytes from one failed execution."""

    test_path = "tests/example.py"
    node_map = {test_path: [f"{test_path}::test_example"]}
    identity = {
        "schema_version": timing_lib.PYTEST_WORKLOAD_SCHEMA_VERSION,
        "predicate_provenance": timing_lib.PYTEST_WORKLOAD_PREDICATE_PROVENANCE,
        "test_paths": [test_path],
        "source_digests": {test_path: "sha256:" + "1" * 64},
        "pytest_version": "9.0.2",
        "config_path": "pytest.ini",
        "config_digest": "sha256:" + "2" * 64,
        "node_map_digest": timing_lib.pytest_node_map_digest(node_map),
    }
    record = ToolRunRecord(
        tool="atlas.python-governance",
        category="external",
        output_format="text",
        status="failed",
        preflight_status="ok",
        started_at="2026-09-01T14:54:16+00:00",
        duration_ms=321.5,
        exit_code=1,
        mode="default",
        regime="serialized",
    )
    raw_record = timing_lib.serialize_tool_run_record(record)
    argv = [sys.executable, "-m", "pytest", test_path, "-q"]
    receipt = {
        "argv": argv,
        "attempt_id": "a" * 32,
        "cwd": ".",
        "node_ids_by_path": node_map,
        "schema_version": "policyos.timing.pytest_execution_receipt.v1",
        "timing_key": "atlas.python-governance:default",
        "tool_run_record": raw_record,
        "tool_run_record_digest": (
            "sha256:" + hashlib.sha256(raw_record.encode("utf-8")).hexdigest()
        ),
        "workload_identity": identity,
    }
    evidence_path = (
        tmp_path / "docs" / "superpowers" / "timing-evidence" / "atlas-python-governance.jsonl"
    )
    evidence_path.parent.mkdir(parents=True)
    evidence_path.write_text(
        json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "REPO_ROOT", tmp_path)
    payload = {
        "lanes": [
            {
                "timing_key": "atlas.python-governance:default",
                "tool": "atlas.python-governance",
                "mode": "default",
                "command": shlex.join(argv),
                "samples_ms": [],
                "measured_p95_ms": None,
                "recommended_timeout_ms": None,
                "source_refs": ["docs/superpowers/timing-evidence/atlas-python-governance.jsonl:1"],
                "workload_identity": identity,
                "sample_admission_predicate": "declared_healthy_terminal:v1",
                "regime": "serialized",
            }
        ]
    }

    assert _catalog_evidence_violations(payload) == []
    stale_identity = {**identity, "source_digests": {test_path: "sha256:" + "3" * 64}}
    stale_lane = {**payload["lanes"][0], "workload_identity": stale_identity}
    _raw, identity_violations = _pytest_execution_receipt_record(stale_lane, receipt)
    assert "atlas.python-governance:default:uncited_tool_run_record:receipt_identity" in (
        identity_violations
    )
    receipt["node_ids_by_path"][test_path] = [f"{test_path}::tampered"]
    evidence_path.write_text(
        json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    assert "atlas.python-governance:default:uncited_tool_run_record:receipt_node_map" in (
        _catalog_evidence_violations(payload)
    )
    receipt["argv"] = [sys.executable, "-m", "pytest", "tests/other.py", "-q"]
    evidence_path.write_text(
        json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    assert (
        "atlas.python-governance:default:uncited_tool_run_record:receipt_argv"
        in _catalog_evidence_violations(payload)
    )


def test_timing_budget_evidence_rejects_samples_swapped_between_workloads() -> None:
    """Catch pooled receipt ranges accepting another lane's duration."""

    payload = json.loads(TIMING_BUDGET_CATALOG.read_text(encoding="utf-8"))
    swapped = copy.deepcopy(payload)
    lanes = swapped["lanes"]
    assert isinstance(lanes, list)
    check = next(
        lane
        for lane in lanes
        if isinstance(lane, dict)
        and lane.get("timing_key")
        == "quality.validation.check_layer3_gy_depth_n_universality_contract:check"
    )
    corrupt = next(
        lane
        for lane in lanes
        if isinstance(lane, dict)
        and lane.get("timing_key")
        == (
            "quality.validation.check_layer3_gy_depth_n_universality_contract:"
            "corrupt-field-drift-check"
        )
    )
    check.update(
        samples_ms=[9090.0],
        measured_p95_ms=9090.0,
        recommended_timeout_ms=18180.0,
    )
    corrupt.update(
        samples_ms=[104410.0],
        measured_p95_ms=104410.0,
        recommended_timeout_ms=208820.0,
    )

    violations = _catalog_evidence_violations(swapped)
    assert any("depth_n_universality_contract:check" in item for item in violations)
    assert any("corrupt-field-drift-check" in item for item in violations)


def test_timing_budget_evidence_rejects_receipts_swapped_with_samples() -> None:
    """Catch lane swaps that preserve sample-to-citation cardinality and durations."""

    payload = json.loads(TIMING_BUDGET_CATALOG.read_text(encoding="utf-8"))
    swapped = copy.deepcopy(payload)
    lanes = swapped["lanes"]
    assert isinstance(lanes, list)
    check = next(
        lane
        for lane in lanes
        if isinstance(lane, dict)
        and lane.get("timing_key")
        == "quality.validation.check_layer3_gy_depth_n_universality_contract:check"
    )
    corrupt = next(
        lane
        for lane in lanes
        if isinstance(lane, dict)
        and lane.get("timing_key")
        == (
            "quality.validation.check_layer3_gy_depth_n_universality_contract:"
            "corrupt-field-drift-check"
        )
    )
    measurement_fields = (
        "samples_ms",
        "measured_p95_ms",
        "recommended_timeout_ms",
        "source_refs",
    )
    check_measurements = {field: check[field] for field in measurement_fields}
    corrupt_measurements = {field: corrupt[field] for field in measurement_fields}
    check.update(corrupt_measurements)
    corrupt.update(check_measurements)

    violations = _catalog_evidence_violations(swapped)
    assert any(item.endswith(":uncited_workload:--check") for item in violations)
    assert any(
        item.endswith(":uncited_workload:--corrupt-field-drift-check") for item in violations
    )


def test_timing_budget_evidence_rejects_same_mode_cross_tool_swaps() -> None:
    """Catch action-only binding that accepts another tool's same-mode receipts."""

    payload = json.loads(TIMING_BUDGET_CATALOG.read_text(encoding="utf-8"))
    swapped = copy.deepcopy(payload)
    lanes = swapped["lanes"]
    assert isinstance(lanes, list)
    depth_check = next(
        lane
        for lane in lanes
        if isinstance(lane, dict)
        and lane.get("timing_key")
        == "quality.validation.check_layer3_gy_depth_n_universality_contract:check"
    )
    confidence_check = next(
        lane
        for lane in lanes
        if isinstance(lane, dict)
        and lane.get("timing_key") == "quality.validation.check_layer3_gy_confidence_ledger:check"
    )
    measurement_fields = (
        "samples_ms",
        "measured_p95_ms",
        "recommended_timeout_ms",
        "source_refs",
    )
    depth_measurements = {field: depth_check[field] for field in measurement_fields}
    confidence_measurements = {field: confidence_check[field] for field in measurement_fields}
    depth_check.update(confidence_measurements)
    confidence_check.update(depth_measurements)

    violations = _catalog_evidence_violations(swapped)
    assert any("depth_n_universality_contract:check" in item for item in violations)
    assert any("confidence_ledger:check" in item for item in violations)


def test_atlas_python_governance_lane_names_one_exact_runnable_workload() -> None:
    """Bind the current Atlas lane to its complete live pytest workload identity."""

    payload = json.loads(TIMING_BUDGET_CATALOG.read_text(encoding="utf-8"))
    lanes = payload["lanes"]
    assert isinstance(lanes, list)
    atlas = next(
        lane
        for lane in lanes
        if isinstance(lane, dict) and lane.get("timing_key") == "atlas.python-governance:default"
    )

    identity_payload = atlas.get("workload_identity")
    assert isinstance(identity_payload, dict)
    assert set(identity_payload) == {
        "schema_version",
        "predicate_provenance",
        "test_paths",
        "source_digests",
        "pytest_version",
        "config_path",
        "config_digest",
        "node_map_digest",
    }
    assert atlas["command"] == (
        "uv run --frozen --extra test --with 'jsonschema>=4.25' python -m pytest "
        "architecture/atlas_surfaces/test_frontend_disposition_register.py "
        "architecture/atlas_surfaces/test_status_retirement_inventory.py -q"
    )
    assert atlas["source_refs"] == [
        "docs/superpowers/timing-evidence/2026-09-01-atlas-python-governance.jsonl:1"
    ]
    assert atlas["sample_admission_predicate"] == "declared_healthy_terminal:v1"
    assert atlas["regime"] == "serialized"
    assert atlas["samples_ms"] == []
    assert atlas["measured_p95_ms"] is None
    assert atlas["recommended_timeout_ms"] is None
    evidence_path = REPO_ROOT / atlas["source_refs"][0].rsplit(":", 1)[0]
    evidence_lines = evidence_path.read_text(encoding="utf-8").splitlines()
    assert len(evidence_lines) == 1
    receipt = json.loads(evidence_lines[0])
    assert set(receipt) == {
        "argv",
        "attempt_id",
        "cwd",
        "node_ids_by_path",
        "schema_version",
        "timing_key",
        "tool_run_record",
        "tool_run_record_digest",
        "workload_identity",
    }
    assert receipt["schema_version"] == "policyos.timing.pytest_execution_receipt.v1"
    assert re.fullmatch(r"[0-9a-f]{32}", receipt["attempt_id"])
    assert receipt["timing_key"] == atlas["timing_key"]
    assert receipt["cwd"] == "."
    assert receipt["argv"] == shlex.split(atlas["command"])
    assert receipt["workload_identity"] != identity_payload
    assert receipt["workload_identity"]["test_paths"] == identity_payload["test_paths"]
    assert (
        timing_lib.pytest_node_map_digest(receipt["node_ids_by_path"])
        == receipt["workload_identity"]["node_map_digest"]
    )
    raw_record = receipt["tool_run_record"]
    assert isinstance(raw_record, str)
    assert receipt["tool_run_record_digest"] == (
        "sha256:" + hashlib.sha256(raw_record.encode("utf-8")).hexdigest()
    )
    record = ToolRunRecord(**json.loads(raw_record))
    assert record.tool == "atlas.python-governance"
    assert record.category == "external"
    assert record.mode == "default"
    assert record.regime == "serialized"
    assert record.status == "failed"
    assert record.preflight_status == "ok"
    assert record.exit_code == 1
    admission = admit_duration_sample(record)
    assert not admission.admitted
    assert admission.reason == "terminal_not_declared_healthy"
    assert not any(
        violation.startswith("atlas.python-governance:default:")
        for violation in _catalog_evidence_violations(payload)
    )
    command_test_paths = [
        token
        for token in shlex.split(atlas["command"])
        if token.startswith("architecture/") and Path(token).name.startswith("test_")
    ]
    assert command_test_paths == [
        "architecture/atlas_surfaces/test_frontend_disposition_register.py",
        "architecture/atlas_surfaces/test_status_retirement_inventory.py",
    ]
    assert Path(sys.prefix).resolve() == (REPO_ROOT / ".venv").resolve()
    collected = _live_pytest_node_map(tuple(command_test_paths))
    lane = next(
        lane
        for lane in load_timing_budget_catalog()
        if lane.timing_key == "atlas.python-governance:default"
    )
    assert lane.workload_identity is not None
    timing_lib.verify_pytest_workload_identity(
        lane.workload_identity,
        command_test_paths=tuple(command_test_paths),
        source_bytes={path: (REPO_ROOT / path).read_bytes() for path in command_test_paths},
        node_ids_by_path=collected,
        pytest_version=pytest.__version__,
        config_path="pytest.ini",
        config_bytes=(REPO_ROOT / "pytest.ini").read_bytes(),
    )
    assert all("<" not in lane["command"] for lane in lanes if isinstance(lane, dict))
    assert not any(
        isinstance(lane, dict) and lane.get("timing_key") == "atlas.status-governance:default"
        for lane in lanes
    )


def test_atlas_python_governance_workload_identity_rejects_same_cardinality_node_swap() -> None:
    """Reject a different parametrized node map even when its scalar count is unchanged."""

    test_path = "architecture/atlas_surfaces/test_example.py"
    source_bytes = {test_path: b"def test_example(): pass\n"}
    config_bytes = b"[pytest]\n"
    original = {test_path: (f"{test_path}::test_example[a]", f"{test_path}::test_example[b]")}
    identity = timing_lib.PytestWorkloadIdentity(
        schema_version="policyos.timing.pytest_workload.v1",
        predicate_provenance="recomputed",
        test_paths=(test_path,),
        source_digests=(
            (test_path, "sha256:" + hashlib.sha256(source_bytes[test_path]).hexdigest()),
        ),
        pytest_version="9.0.2",
        config_path="pytest.ini",
        config_digest="sha256:" + hashlib.sha256(config_bytes).hexdigest(),
        node_map_digest=timing_lib.pytest_node_map_digest(original),
    )
    timing_lib.verify_pytest_workload_identity(
        identity,
        command_test_paths=(test_path,),
        source_bytes=source_bytes,
        node_ids_by_path=original,
        pytest_version="9.0.2",
        config_path="pytest.ini",
        config_bytes=config_bytes,
    )
    swapped = {test_path: (f"{test_path}::test_example[a]", f"{test_path}::test_example[c]")}
    assert sum(map(len, original.values())) == sum(map(len, swapped.values()))
    with pytest.raises(ValueError, match="node map digest"):
        timing_lib.verify_pytest_workload_identity(
            identity,
            command_test_paths=(test_path,),
            source_bytes=source_bytes,
            node_ids_by_path=swapped,
            pytest_version="9.0.2",
            config_path="pytest.ini",
            config_bytes=config_bytes,
        )


@pytest.mark.parametrize(
    ("corruption", "message"),
    [
        ("schema", "unsupported schema version"),
        ("provenance", "predicate must be recomputed"),
        ("surplus_digest", "digest every selected source exactly once"),
    ],
)
def test_pytest_workload_verifier_rejects_invalid_direct_identity(
    corruption: str,
    message: str,
) -> None:
    """Keep direct callers on the same identity contract as catalog-loaded callers."""

    test_path = "architecture/atlas_surfaces/test_example.py"
    source = b"def test_example(): pass\n"
    config = b"[pytest]\n"
    node_map = {test_path: (f"{test_path}::test_example",)}
    identity = timing_lib.PytestWorkloadIdentity(
        schema_version=timing_lib.PYTEST_WORKLOAD_SCHEMA_VERSION,
        predicate_provenance=timing_lib.PYTEST_WORKLOAD_PREDICATE_PROVENANCE,
        test_paths=(test_path,),
        source_digests=((test_path, "sha256:" + hashlib.sha256(source).hexdigest()),),
        pytest_version="9.0.2",
        config_path="pytest.ini",
        config_digest="sha256:" + hashlib.sha256(config).hexdigest(),
        node_map_digest=timing_lib.pytest_node_map_digest(node_map),
    )
    if corruption == "schema":
        identity = dataclasses.replace(identity, schema_version="unsupported.v99")
    elif corruption == "provenance":
        identity = dataclasses.replace(identity, predicate_provenance="consumer_asserted")
    else:
        identity = dataclasses.replace(
            identity,
            source_digests=(*identity.source_digests, ("surplus.py", "sha256:" + "0" * 64)),
        )

    with pytest.raises(ValueError, match=message):
        timing_lib.verify_pytest_workload_identity(
            identity,
            command_test_paths=(test_path,),
            source_bytes={test_path: source},
            node_ids_by_path=node_map,
            pytest_version="9.0.2",
            config_path="pytest.ini",
            config_bytes=config,
        )


def test_n11_closeout_catalog_includes_every_supplied_expensive_lane() -> None:
    """Catch supplied corruption/warm/cold measurements disappearing from the catalog."""

    payload = json.loads(TIMING_BUDGET_CATALOG.read_text(encoding="utf-8"))
    lanes = {
        lane["timing_key"]: lane
        for lane in payload["lanes"]
        if isinstance(lane, dict) and isinstance(lane.get("timing_key"), str)
    }
    prefix = "quality.validation.check_layer3_gy_confidence_ledger:"
    assert lanes[f"{prefix}write"]["samples_ms"][-2:] == [1086000.0, 951000.0]
    assert lanes[f"{prefix}check"]["samples_ms"][-1:] == [951000.0]
    assert lanes[f"{prefix}corrupt-field-drift-check"]["samples_ms"] == [937000.0]
    assert lanes[f"{prefix}warm-closeout"]["samples_ms"] == [975000.0]
    assert lanes[f"{prefix}cold-rederive"]["samples_ms"] == [952000.0]


def test_timing_budget_lanes_keep_unmeasured_catalog_entries_before_local_runs(
    tmp_path: Path,
) -> None:
    """Catch a requested no-sample lane disappearing before a timing log exists."""

    catalog_path = tmp_path / "timing_budgets.json"
    catalog_path.write_text(
        json.dumps(
            {
                "lanes": [
                    {
                        "timing_key": "tests.requested:default",
                        "tool": "tests.requested",
                        "mode": "default",
                        "command": "pytest tests/requested.py",
                        "samples_ms": [],
                        "measured_p95_ms": None,
                        "recommended_timeout_ms": None,
                        "source_refs": ["docs/receipt.md:2"],
                        "sample_admission_predicate": "manual_journal_excerpt:v1",
                        "regime": "serialized",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    lanes = summarize_timing_budget_lanes([], load_timing_budget_catalog(catalog_path))

    assert len(lanes) == 1
    assert lanes[0].timing_key == "tests.requested:default"
    assert lanes[0].state == "unmeasured"
    assert lanes[0].local_runs == 0


def test_timing_budget_lane_reports_completed_duration_above_measured_p95() -> None:
    """Catch a completed local lane exceeding its measured p95 without a finding."""

    catalog = load_timing_budget_catalog_data(
        {
            "lanes": [
                {
                    "timing_key": "tests.example:check",
                    "tool": "tests.example",
                    "mode": "check",
                    "command": "pytest tests/example.py --check",
                    "samples_ms": [100.0, 200.0],
                    "measured_p95_ms": 200.0,
                    "recommended_timeout_ms": 400.0,
                    "source_refs": ["docs/receipt.md:3"],
                    "sample_admission_predicate": "manual_journal_excerpt:v1",
                    "regime": "serialized",
                }
            ]
        }
    )

    lanes = summarize_timing_budget_lanes(
        [
            ToolRunRecord(
                tool="tests.example",
                category="tests",
                output_format="text",
                status="ok",
                preflight_status="ok",
                started_at="2026-08-02T10:00:00+00:00",
                duration_ms=201.0,
                exit_code=0,
                mode="check",
            )
        ],
        catalog,
    )

    assert lanes[0].state == "over_budget"
    assert lanes[0].over_budget_runs == 1


def test_external_suite_runner_preserves_child_streams_and_nonzero_exit(tmp_path: Path) -> None:
    """Catch an external runner that changes child semantics or skips timing persistence."""

    timing_log = tmp_path / "timing.jsonl"
    environment = os.environ.copy()
    environment["POLISYOS_TOOLS_TIMING_LOG"] = str(timing_log)
    result = subprocess.run(  # noqa: S603 - trusted local runner and interpreter fixture.
        [
            sys.executable,
            str(TIMED_SUITE_RUNNER),
            "--lane",
            "tests.external.failure",
            "--",
            sys.executable,
            "-c",
            "import sys; print('child-out'); print('child-err', file=sys.stderr); raise SystemExit(7)",
        ],
        cwd=REPO_ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 7
    assert result.stdout == "child-out\n"
    assert result.stderr == "child-err\n"
    records = _records(timing_log)
    assert len(records) == 1
    assert records[0]["tool"] == "tests.external.failure"
    assert records[0]["mode"] == "default"
    assert records[0]["status"] == "failed"
    assert records[0]["exit_code"] == 7


def test_external_suite_runner_emits_same_child_pytest_workload_receipt(
    tmp_path: Path,
) -> None:
    """Bind the timing record to the exact pytest nodes collected by that child."""

    scratch_parent = REPO_ROOT / "_build" / "test-timing-receipts"
    scratch_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch_parent) as raw_scratch:
        scratch = Path(raw_scratch)
        test_path = scratch / "test_receipt_fixture.py"
        test_path.write_text(
            "def test_alpha():\n    pass\n\ndef test_beta():\n    pass\n",
            encoding="utf-8",
        )
        relative_test_path = test_path.relative_to(REPO_ROOT).as_posix()
        receipt_path = scratch / "receipt.jsonl"
        relative_receipt_path = receipt_path.relative_to(REPO_ROOT).as_posix()
        timing_log = tmp_path / "timing.jsonl"
        environment = os.environ.copy()
        environment["POLISYOS_TOOLS_TIMING_LOG"] = str(timing_log)
        argv = [sys.executable, "-m", "pytest", relative_test_path, "-q"]

        result = subprocess.run(  # noqa: S603 - trusted local runner and fixture.
            [
                sys.executable,
                str(TIMED_SUITE_RUNNER),
                "--lane",
                "tests.external:default",
                "--capture-pytest-workload",
                "--receipt-output",
                relative_receipt_path,
                "--",
                *argv,
            ],
            cwd=REPO_ROOT,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        lines = receipt_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        receipt = json.loads(lines[0])
        assert set(receipt) == {
            "argv",
            "attempt_id",
            "cwd",
            "node_ids_by_path",
            "schema_version",
            "timing_key",
            "tool_run_record",
            "tool_run_record_digest",
            "workload_identity",
        }
        assert receipt["schema_version"] == "policyos.timing.pytest_execution_receipt.v1"
        assert re.fullmatch(r"[0-9a-f]{32}", receipt["attempt_id"])
        assert receipt["timing_key"] == "tests.external:default"
        assert receipt["cwd"] == "."
        assert receipt["argv"] == argv
        raw_record = receipt["tool_run_record"]
        assert receipt["tool_run_record_digest"] == (
            "sha256:" + hashlib.sha256(raw_record.encode("utf-8")).hexdigest()
        )
        record = ToolRunRecord(**json.loads(raw_record))
        assert record.tool == "tests.external"
        assert record.mode == "default"
        assert record.exit_code == 0
        node_map = {
            relative_test_path: [
                f"{relative_test_path}::test_alpha",
                f"{relative_test_path}::test_beta",
            ]
        }
        assert receipt["node_ids_by_path"] == node_map
        identity = receipt["workload_identity"]
        assert identity["test_paths"] == [relative_test_path]
        assert identity["source_digests"] == {
            relative_test_path: "sha256:" + hashlib.sha256(test_path.read_bytes()).hexdigest()
        }
        assert identity["node_map_digest"] == timing_lib.pytest_node_map_digest(node_map)
        assert identity["config_path"] == "pytest.ini"
        assert identity["config_digest"] == (
            "sha256:" + hashlib.sha256((REPO_ROOT / "pytest.ini").read_bytes()).hexdigest()
        )

        extra_directory = scratch / "extra"
        extra_directory.mkdir()
        (extra_directory / "test_extra.py").write_text(
            "def test_extra():\n    pass\n",
            encoding="utf-8",
        )
        escaped_receipt = scratch / "escaped-receipt.jsonl"
        escaped_argv = [
            sys.executable,
            "-m",
            "pytest",
            relative_test_path,
            extra_directory.relative_to(REPO_ROOT).as_posix(),
            "-q",
        ]
        escaped = subprocess.run(  # noqa: S603 - adversarial local runner fixture.
            [
                sys.executable,
                str(TIMED_SUITE_RUNNER),
                "--lane",
                "tests.external:default",
                "--capture-pytest-workload",
                "--receipt-output",
                escaped_receipt.relative_to(REPO_ROOT).as_posix(),
                "--",
                *escaped_argv,
            ],
            cwd=REPO_ROOT,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )
        assert escaped.returncode != 0
        assert not escaped_receipt.exists()
        assert "pytest receipt collected nodes outside the selected paths" in (
            escaped.stdout + escaped.stderr
        )

        filtered_receipt = scratch / "filtered-receipt.jsonl"
        filtered_argv = [
            sys.executable,
            "-m",
            "pytest",
            relative_test_path,
            "-k",
            "alpha",
            "-q",
        ]
        filtered = subprocess.run(  # noqa: S603 - adversarial local runner fixture.
            [
                sys.executable,
                str(TIMED_SUITE_RUNNER),
                "--lane",
                "tests.external:default",
                "--capture-pytest-workload",
                "--receipt-output",
                filtered_receipt.relative_to(REPO_ROOT).as_posix(),
                "--",
                *filtered_argv,
            ],
            cwd=REPO_ROOT,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )
        assert filtered.returncode != 0
        assert not filtered_receipt.exists()
        assert "pytest receipt selection changed the complete collected workload" in (
            filtered.stdout + filtered.stderr
        )

        blocked_receipt = scratch / "blocked-receipt.jsonl"
        blocked_receipt.write_text("stale receipt must not survive\n", encoding="utf-8")
        blocked_argv = [
            sys.executable,
            "-m",
            "pytest",
            relative_test_path,
            "-q",
            "-p",
            "no:tools.quality.testing.pytest_workload_receipt",
        ]
        blocked = subprocess.run(  # noqa: S603 - adversarial local runner fixture.
            [
                sys.executable,
                str(TIMED_SUITE_RUNNER),
                "--lane",
                "tests.external:default",
                "--capture-pytest-workload",
                "--receipt-output",
                blocked_receipt.relative_to(REPO_ROOT).as_posix(),
                "--",
                *blocked_argv,
            ],
            cwd=REPO_ROOT,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )
        assert blocked.returncode == 74
        assert not blocked_receipt.exists()
        assert "could not persist pytest execution receipt" in blocked.stderr


def test_timed_receipt_consumer_rejects_a_c7_shaped_sidecar(tmp_path: Path) -> None:
    """A generic timing reader must reject strict-C7 envelope substitution."""

    sidecar = tmp_path / "collection.json"
    sidecar.write_text(
        json.dumps(
            {
                "schema_version": "policyos.ukraine.c7.workload_receipt.v2",
                "attempt_id": "attempt-1",
                "node_ids_by_path": {},
                "workload_identity": {},
                "collection_context": {"profile": "policyos.ukraine.c7.collection.v1"},
            }
        ),
        encoding="utf-8",
    )
    record = ToolRunRecord(
        tool="tests.external",
        category="external",
        output_format="text",
        status="completed",
        preflight_status="ready",
        started_at="2026-12-16T00:00:00Z",
        duration_ms=1.0,
        exit_code=0,
    )
    with pytest.raises(ValueError, match="generic three-field workload sidecar"):
        _bound_execution_receipt(
            attempt_id="attempt-1",
            timing_key="tests.external:default",
            cwd=REPO_ROOT,
            argv=[],
            selected_paths=(),
            sidecar_path=sidecar,
            records=[record],
        )


def test_external_suite_runner_rejects_mixed_c7_receipt_context(tmp_path: Path) -> None:
    """A C7 phase request cannot be silently combined with generic timing capture."""

    scratch_parent = REPO_ROOT / "_build" / "test-timing-receipts"
    scratch_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch_parent) as raw_scratch:
        scratch = Path(raw_scratch)
        test_path = scratch / "test_mixed_context.py"
        marker = scratch / "child-ran"
        test_path.write_text(
            "from pathlib import Path\n"
            f"def test_marker(): Path({str(marker)!r}).write_text('ran')\n",
            encoding="utf-8",
        )
        relative_test_path = test_path.relative_to(REPO_ROOT).as_posix()
        receipt_path = scratch / "mixed-receipt.jsonl"
        timing_log = tmp_path / "timing.jsonl"
        environment = os.environ.copy()
        environment["POLISYOS_TOOLS_TIMING_LOG"] = str(timing_log)
        for name in (
            "POLISYOS_PYTEST_RECEIPT_OUTPUT_ROOT",
            "POLISYOS_PYTEST_RECEIPT_PHASES_SIDECAR",
            "POLISYOS_PYTEST_RECEIPT_CODE_ROOT",
        ):
            environment.pop(name, None)
        environment["POLISYOS_PYTEST_RECEIPT_PHASES_SIDECAR"] = str(
            scratch / "unexpected-c7-phases.json"
        )
        result = subprocess.run(
            [
                sys.executable,
                str(TIMED_SUITE_RUNNER),
                "--lane",
                "tests.external:default",
                "--capture-pytest-workload",
                "--receipt-output",
                receipt_path.relative_to(REPO_ROOT).as_posix(),
                "--",
                sys.executable,
                "-m",
                "pytest",
                relative_test_path,
                "-q",
            ],
            cwd=REPO_ROOT,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 2
        assert "C7-only receipt context" in result.stderr
        assert not marker.exists()
        assert not receipt_path.exists()


def test_timing_persistence_failure_does_not_change_child_result(tmp_path: Path) -> None:
    """Catch telemetry storage failure escaping across the command-semantics boundary."""

    unwritable_log = tmp_path / "is-a-directory"
    unwritable_log.mkdir()
    environment = os.environ.copy()
    environment["POLISYOS_TOOLS_TIMING_LOG"] = str(unwritable_log)
    result = subprocess.run(  # noqa: S603 - trusted local runner and interpreter fixture.
        [
            sys.executable,
            str(TIMED_SUITE_RUNNER),
            "--lane",
            "tests.external.telemetry-failure",
            "--",
            sys.executable,
            "-c",
            "import sys; print('child-out'); raise SystemExit(7)",
        ],
        cwd=REPO_ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 7
    assert result.stdout == "child-out\n"
    assert "could not persist tool timing telemetry" in result.stderr


def test_external_suite_runner_splits_explicit_tool_and_mode_lane(tmp_path: Path) -> None:
    """Catch a colon lane being persisted as a tool name while its mode stays default."""

    timing_log = tmp_path / "timing.jsonl"
    environment = os.environ.copy()
    environment["POLISYOS_TOOLS_TIMING_LOG"] = str(timing_log)
    result = subprocess.run(  # noqa: S603 - trusted local runner and interpreter fixture.
        [
            sys.executable,
            str(TIMED_SUITE_RUNNER),
            "--lane",
            "tests.external:check",
            "--",
            sys.executable,
            "-c",
            "raise SystemExit(0)",
        ],
        cwd=REPO_ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    records = _records(timing_log)
    assert len(records) == 1
    assert records[0]["tool"] == "tests.external"
    assert records[0]["mode"] == "check"


@pytest.mark.parametrize("termination_signal", [signal.SIGTERM, signal.SIGKILL])
def test_external_suite_runner_preserves_signal_termination(
    tmp_path: Path,
    termination_signal: signal.Signals,
) -> None:
    """Catch any signal-killed child being converted into a normal process exit."""

    timing_log = tmp_path / "timing.jsonl"
    environment = os.environ.copy()
    environment["POLISYOS_TOOLS_TIMING_LOG"] = str(timing_log)
    result = subprocess.run(  # noqa: S603 - trusted local signal-preservation fixture.
        [
            sys.executable,
            str(TIMED_SUITE_RUNNER),
            "--lane",
            "tests.external.signal",
            "--",
            sys.executable,
            "-c",
            (f"import os, signal; os.kill(os.getpid(), signal.Signals({int(termination_signal)}))"),
        ],
        cwd=REPO_ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == -termination_signal
    records = _records(timing_log)
    assert len(records) == 1
    assert records[0]["status"] == "failed"
    assert records[0]["exit_code"] == -termination_signal


SALVAGED_TIMING_RECORDS = (
    REPO_ROOT
    / "docs"
    / "superpowers"
    / "timing-evidence"
    / "2026-08-17-salvaged-timing-records.jsonl"
)

# Measured 2026-08-17 by reading every module that defines ``corrupt_field_drift_check`` and
# pairing the status it returns on DETECTION with the exit code ``main`` maps that status to.
# Seven of the fifteen report "fail" when the mutation was detected -- the correct outcome -- so
# their healthy terminal is exit 1. Six of those seven map their DEFECT to exit 0, which is why
# the default {0} does not merely drop good samples there: it admits exactly the failures.
INVERTED_CORRUPT_LANES = {
    "check_layer3_gy_acquisition_contract",
    "check_layer3_gy_depth_n_universality_contract",
    "check_layer3_gy_generation_cycle_contract",
    "check_layer3_gy_generation_cycle_disposition_ledger",
    "check_layer3_gy_joint_simulation_horizon_contract",
    "check_layer3_gy_promotion_contract",
    "check_layer3_gy_second_domain_pack",
    "check_layer3_gy_value_gate_contract",
}
NORMAL_CORRUPT_LANES = {
    "check_grounding_active_controller_contract",
    "check_grounding_admission_contract",
    "check_grounding_benchmark_contract",
    "check_grounding_bind_contract",
    "check_grounding_credal_reference_contract",
    "check_grounding_relation_contract",
    "check_layer3_gy_confidence_ledger",
}
CORRUPT_DRIFT_MODE = "corrupt-field-drift-check"


def _salvaged_records() -> list[ToolRunRecord]:
    lines = SALVAGED_TIMING_RECORDS.read_text(encoding="utf-8").splitlines()
    return [ToolRunRecord(**json.loads(json.loads(line)["raw"])) for line in lines if line.strip()]


def test_salvaged_corrupt_lane_run_at_exit_one_is_admitted_as_a_sample() -> None:
    """The completed corrupt-drift run today's proxy drops must become an admissible sample."""

    declarations = load_healthy_terminal_declarations()
    fixtures = [
        record
        for record in _salvaged_records()
        if record.tool.endswith("check_layer3_gy_second_domain_pack")
        and record.mode == CORRUPT_DRIFT_MODE
    ]
    assert fixtures, "salvaged evidence must retain the exit-1 second_domain_pack fixture"

    for record in fixtures:
        assert record.exit_code == 1
        assert record.status == "failed"  # the harness proxy, contradicted by the lane contract
        admission = admit_duration_sample(
            record,
            healthy_terminal_exit_codes=healthy_terminal_exit_codes_for(
                record.tool, record.mode, declarations
            ),
        )
        assert admission.admitted, admission.reason
        assert admission.reason == "declared_healthy_terminal"


def test_killed_run_stays_inadmissible_even_when_its_exit_code_is_declared_healthy() -> None:
    """A killed run's duration measures the cap, not the lane, under every declaration."""

    killed = ToolRunRecord(
        tool="quality.validation.check_layer3_gy_second_domain_pack",
        category="quality",
        output_format="json",
        status="killed",
        preflight_status="ok",
        started_at="2026-08-13T09:52:04.088329+00:00",
        duration_ms=526_392.0,
        exit_code=1,
        mode=CORRUPT_DRIFT_MODE,
    )
    admission = admit_duration_sample(killed, healthy_terminal_exit_codes=(0, 1, 2))
    assert not admission.admitted
    assert admission.reason == "no_terminal_decision:killed"


@pytest.mark.parametrize(
    ("record_kwargs", "expected_reason"),
    [
        ({"status": "failed", "exit_code": -9, "duration_ms": 900.0}, "signal_death"),
        (
            {
                "status": "skipped",
                "exit_code": 78,
                "duration_ms": 0.0,
                "preflight_status": "quarantined",
            },
            "skipped",
        ),
        ({"status": "ok", "exit_code": 0, "duration_ms": 0.0}, "zero_duration"),
        (
            {"status": "running", "exit_code": 0, "duration_ms": 10.0},
            "no_terminal_decision:running",
        ),
        ({"status": "ok", "exit_code": 0, "duration_ms": 10.0, "tool": ""}, "malformed_record"),
    ],
)
def test_non_terminal_records_stay_inadmissible_under_a_maximally_wide_declaration(
    record_kwargs: dict[str, object], expected_reason: str
) -> None:
    """No declaration can widen admission to a run that never reached its own terminal."""

    base = {
        "tool": "quality.validation.check_layer3_gy_second_domain_pack",
        "category": "quality",
        "output_format": "json",
        "status": "ok",
        "preflight_status": "ok",
        "started_at": "2026-08-13T09:52:04.088329+00:00",
        "duration_ms": 1000.0,
        "exit_code": 0,
        "mode": CORRUPT_DRIFT_MODE,
    }
    record = ToolRunRecord(**{**base, **record_kwargs})
    admission = admit_duration_sample(record, healthy_terminal_exit_codes=(-9, 0, 1, 2, 78))
    assert not admission.admitted
    assert admission.reason == expected_reason


def test_guardrail_failures_at_exit_one_are_not_admitted_by_the_default_declaration() -> None:
    """Widening exit 1 globally is forbidden: these are truncated failures measuring nothing."""

    declarations = load_healthy_terminal_declarations()
    guardrail_records = [
        record for record in _salvaged_records() if record.tool == "architecture.guardrails"
    ]
    assert guardrail_records, "salvaged evidence must retain the guardrail counter-example"

    for record in guardrail_records:
        assert record.exit_code == 1
        terminals = healthy_terminal_exit_codes_for(record.tool, record.mode, declarations)
        assert terminals == DEFAULT_HEALTHY_TERMINAL_EXIT_CODES
        admission = admit_duration_sample(record, healthy_terminal_exit_codes=terminals)
        assert not admission.admitted
        assert admission.reason == "terminal_not_declared_healthy"


def test_every_corrupt_drift_lane_is_classified_and_declares_its_own_healthy_terminal() -> None:
    """Lock the denominator: a new corrupt-drift lane must be classified, not silently defaulted."""

    defining = {
        path.stem
        for path in VALIDATION_ROOT.rglob("*.py")
        if "def corrupt_field_drift_check" in path.read_text(encoding="utf-8")
    }
    assert defining == INVERTED_CORRUPT_LANES | NORMAL_CORRUPT_LANES, (
        "a corrupt-drift lane was added or removed; classify its healthy terminal by reading the "
        "status it returns on detection and the exit code main maps that status to"
    )

    declarations = load_healthy_terminal_declarations()
    for stem in INVERTED_CORRUPT_LANES:
        terminals = healthy_terminal_exit_codes_for(
            f"quality.validation.{stem}", CORRUPT_DRIFT_MODE, declarations
        )
        assert terminals == (1,), f"{stem} reports success at exit 1 and must declare it"
    for stem in NORMAL_CORRUPT_LANES:
        terminals = healthy_terminal_exit_codes_for(
            f"quality.validation.{stem}", CORRUPT_DRIFT_MODE, declarations
        )
        assert terminals == DEFAULT_HEALTHY_TERMINAL_EXIT_CODES, (
            f"{stem} reports success at exit 0 and must not declare a widened terminal"
        )


def test_declaration_is_resolved_for_both_direct_entry_and_registry_tool_names() -> None:
    """The same module is recorded under two namespaces; both must find the declaration."""

    declarations = load_healthy_terminal_declarations()
    direct = healthy_terminal_exit_codes_for(
        "quality.validation.check_layer3_gy_second_domain_pack", CORRUPT_DRIFT_MODE, declarations
    )
    registry = healthy_terminal_exit_codes_for(
        "validation.check-layer3-gy-second-domain-pack", CORRUPT_DRIFT_MODE, declarations
    )
    assert direct == registry == (1,)


def test_declared_modes_do_not_leak_into_other_modes_of_the_same_tool() -> None:
    """Exit 1 is the completed terminal only in the mode whose contract declares it."""

    declarations = load_healthy_terminal_declarations()
    write_terminals = healthy_terminal_exit_codes_for(
        "quality.validation.check_layer3_gy_second_domain_pack", "write", declarations
    )
    assert write_terminals == DEFAULT_HEALTHY_TERMINAL_EXIT_CODES

    write_failure = ToolRunRecord(
        tool="quality.validation.check_layer3_gy_second_domain_pack",
        category="quality",
        output_format="json",
        status="failed",
        preflight_status="ok",
        started_at="2026-08-13T09:52:04.088329+00:00",
        duration_ms=815_662.044,
        exit_code=1,
        mode="write",
    )
    assert not admit_duration_sample(
        write_failure, healthy_terminal_exit_codes=write_terminals
    ).admitted


def test_lane_summary_counts_a_declared_nonzero_terminal_as_an_admitted_run() -> None:
    """End to end: the catalog projection must see the corrupt lane's completed run."""

    catalog = load_timing_budget_catalog_data(
        {
            "lanes": [
                {
                    "timing_key": timing_key_for(
                        "quality.validation.check_layer3_gy_second_domain_pack",
                        CORRUPT_DRIFT_MODE,
                    ),
                    "tool": "quality.validation.check_layer3_gy_second_domain_pack",
                    "mode": CORRUPT_DRIFT_MODE,
                    "command": "python tools/quality/validation/check_layer3_gy_second_domain_pack.py --corrupt-field-drift-check",
                    "samples_ms": [31661.172],
                    "measured_p95_ms": 31661.172,
                    "recommended_timeout_ms": 63322.344,
                    "source_refs": ["docs/superpowers/timing-evidence/README.md:1"],
                    "sample_admission_predicate": "manual_journal_excerpt:v1",
                    "regime": "serialized",
                }
            ]
        }
    )
    records = [
        record
        for record in _salvaged_records()
        if record.tool.endswith("check_layer3_gy_second_domain_pack")
        and record.mode == CORRUPT_DRIFT_MODE
    ]
    summaries = summarize_timing_budget_lanes(records, catalog)

    assert len(summaries) == 1
    assert summaries[0].admitted_runs == len(records)
    assert summaries[0].inadmissible_runs == 0
    assert summaries[0].local_failures == len(records)  # the retained proxy still says "failed"


def test_default_timing_log_is_durable_and_not_under_tmp() -> None:
    """GY-DI3: a reboot or tmp sweep must not erase the measurement substrate."""

    default_path = default_timing_log_path()

    assert not default_path.is_relative_to(Path(tempfile.gettempdir()))
    assert not str(default_path).startswith(("/tmp/", "/private/tmp/", "/var/tmp/"))
    assert default_path.is_relative_to(REPO_ROOT), "the log must live inside the repository"
    assert default_path.name.endswith(".jsonl")


def test_default_timing_log_location_is_ignored_but_its_evidence_path_is_committed() -> None:
    """Ignored is fine; ignored under /tmp was the defect. Promotion is what protects evidence."""

    default_path = default_timing_log_path()
    ignore_check = subprocess.run(  # noqa: S603 - trusted local git query.
        ["git", "check-ignore", "-q", str(default_path)],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
    )
    assert ignore_check.returncode == 0, "the rolling log must not be committed"

    tracked = subprocess.run(  # noqa: S603 - trusted local git query.
        ["git", "ls-files", "--error-unmatch", str(SALVAGED_TIMING_RECORDS.relative_to(REPO_ROOT))],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
    )
    assert tracked.returncode == 0, "promoted timing evidence must be committed"


def test_default_retention_holds_a_sample_for_every_currently_known_lane() -> None:
    """The retention number is a measurement of the lane count, not a constant."""

    catalogued = {lane.timing_key for lane in load_timing_budget_catalog()}
    observed = {timing_key_for(record.tool, record.mode) for record in _salvaged_records()}
    known_lanes = catalogued | observed

    assert len(known_lanes) <= DEFAULT_TIMING_RETENTION, (
        "retention below the lane count guarantees a lane loses its only sample"
    )
    assert DEFAULT_TIMING_RETENTION // len(known_lanes) >= 25, (
        f"{len(known_lanes)} known lanes need headroom for a p95 to survive a wave; "
        "re-derive the retention default if the lane count moved"
    )


def test_retention_still_caps_the_log_at_the_default_limit(tmp_path: Path) -> None:
    """Raising the default must not disable the cap that keeps the log bounded."""

    log = tmp_path / "timing.jsonl"
    record = ToolRunRecord(
        tool="quality.validation.check_layer3_gy_second_domain_pack",
        category="quality",
        output_format="json",
        status="ok",
        preflight_status="ok",
        started_at="2026-08-13T09:52:04.088329+00:00",
        duration_ms=815_662.044,
        exit_code=0,
        mode="write",
    )
    log.write_text(
        "".join(
            json.dumps(dataclasses.asdict(record), sort_keys=True) + "\n"
            for _ in range(DEFAULT_TIMING_RETENTION + 25)
        ),
        encoding="utf-8",
    )
    append_timing_record(log, record)

    assert len(read_timing_records(log)) == DEFAULT_TIMING_RETENTION


def _catalog_lane_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "timing_key": "quality.validation.check_layer3_gy_second_domain_pack:write",
        "tool": "quality.validation.check_layer3_gy_second_domain_pack",
        "mode": "write",
        "command": "python tools/quality/validation/check_layer3_gy_second_domain_pack.py --write",
        "samples_ms": [815662.044],
        "measured_p95_ms": 815662.044,
        "recommended_timeout_ms": 1631324.088,
        "source_refs": ["docs/superpowers/timing-evidence/README.md:1"],
        "sample_admission_predicate": "declared_healthy_terminal:v1",
        "regime": "contended",
    }
    payload.update(overrides)
    return payload


def test_derived_lane_timing_key_is_the_tool_and_mode_join_the_catalog_already_enforces() -> None:
    """State the join rather than invent one: records carry tool+mode, the catalog keys on both."""

    derived = derive_timing_budget_lanes(_salvaged_records())

    for lane in derived:
        assert lane.timing_key == f"{lane.tool}:{lane.mode}"
        assert lane.timing_key == timing_key_for(lane.tool, lane.mode)


def test_uncatalogued_lanes_name_the_write_lane_whose_absence_stopped_a_wave() -> None:
    """GY-DI2: a lane with real samples must never be silently absent at the point of use."""

    catalog = load_timing_budget_catalog()
    missing = uncatalogued_timing_lanes(_salvaged_records(), catalog)
    missing_keys = {lane.timing_key for lane in missing}

    assert "quality.validation.check_layer3_gy_second_domain_pack:write" in missing_keys
    assert missing_keys.isdisjoint({lane.timing_key for lane in catalog})

    observed = {timing_key_for(record.tool, record.mode) for record in _salvaged_records()}
    catalogued = {lane.timing_key for lane in catalog}
    assert missing_keys == observed - catalogued, "every observed-but-absent lane must be named"


def test_lane_without_an_admitted_sample_gets_no_derived_cap_and_is_marked_declared() -> None:
    """A lane with no successful sample of its own has no budget at all -- it must be declared."""

    derived = {lane.timing_key: lane for lane in derive_timing_budget_lanes(_salvaged_records())}

    # architecture.guardrails only ever recorded real failures; check-udf-perf only ever skipped.
    for key in ("architecture.guardrails:default", "diagnostics.check-udf-perf:default"):
        lane = derived[key]
        assert lane.samples_ms == ()
        assert lane.measured_p95_ms is None
        assert lane.recommended_timeout_ms is None
        assert lane.ceiling_is_declared is True


def test_a_lane_with_no_sample_never_inherits_a_sibling_lanes_number() -> None:
    """The forbidden closure: reconstructing a cap from another mode of the same tool."""

    records = [
        record
        for record in _salvaged_records()
        if record.tool.endswith("check_layer3_gy_second_domain_pack")
    ]
    derived = {lane.timing_key: lane for lane in derive_timing_budget_lanes(records)}
    rederive = derived["quality.validation.check_layer3_gy_second_domain_pack:rederive-audit"]
    write = derived["quality.validation.check_layer3_gy_second_domain_pack:write"]

    assert rederive.measured_p95_ms is not None
    assert write.measured_p95_ms is not None
    assert write.measured_p95_ms != rederive.measured_p95_ms
    assert write.samples_ms and rederive.samples_ms
    assert set(write.samples_ms).isdisjoint(rederive.samples_ms)


def test_derived_lanes_record_the_regime_their_samples_were_measured_in() -> None:
    """A sample carries its regime; an unrecorded regime stays 'unknown' rather than assumed."""

    derived = derive_timing_budget_lanes(_salvaged_records())

    assert derived
    for lane in derived:
        assert lane.regime in {"serialized", "contended", "unknown"}
        assert lane.sample_admission_predicate == SAMPLE_ADMISSION_PREDICATE_ID
    # The salvaged records predate the regime field, so none may claim to be serialized.
    assert {lane.regime for lane in derived} == {"unknown"}


def test_every_committed_catalog_row_records_which_predicate_admitted_its_samples() -> None:
    """A widened predicate must be visible rather than silent."""

    for lane in load_timing_budget_catalog():
        assert lane.sample_admission_predicate in SAMPLE_ADMISSION_PREDICATE_IDS
        assert lane.regime in {"serialized", "contended", "unknown"}


@pytest.mark.parametrize(
    "corruption",
    [
        {"sample_admission_predicate": "whatever_i_felt_like"},
        {"regime": "quiet_host"},
        {"regime": ""},
    ],
)
def test_catalog_rejects_an_unknown_predicate_or_regime(corruption: dict[str, object]) -> None:
    """Verify the verifier: a corrupted provenance field must fail the catalog loader."""

    with pytest.raises(ValueError):
        load_timing_budget_catalog_data({"lanes": [_catalog_lane_payload(**corruption)]})


def test_catalog_requires_the_provenance_fields_rather_than_defaulting_them() -> None:
    """An omitted predicate or regime must fail, not silently inherit a default."""

    for omitted in ("sample_admission_predicate", "regime"):
        payload = _catalog_lane_payload()
        del payload[omitted]
        with pytest.raises(ValueError):
            load_timing_budget_catalog_data({"lanes": [payload]})


def test_report_names_unbudgeted_lanes_at_the_point_of_use(tmp_path: Path) -> None:
    """An executor must learn its lane is unbudgeted before spending a run to find out."""

    from tools.cli import _render_timing_text, _summary_payload

    log = tmp_path / "timing.jsonl"
    log.write_text(
        "".join(
            json.dumps(json.loads(line)["raw"] and json.loads(json.loads(line)["raw"])) + "\n"
            for line in SALVAGED_TIMING_RECORDS.read_text(encoding="utf-8").splitlines()
        ),
        encoding="utf-8",
    )
    payload = _summary_payload(5, log)
    rendered = _render_timing_text(payload)

    assert isinstance(payload["uncatalogued_lanes"], list)
    assert payload["uncatalogued_lanes"], "the salvaged log contains uncatalogued lanes"
    assert "quality.validation.check_layer3_gy_second_domain_pack:write" in rendered
    assert "ABSENT from the budget catalog" in rendered
    assert "a ceiling must be DECLARED and recorded as supplied" in rendered


def test_nearest_rank_p95_is_the_maximum_below_the_published_threshold() -> None:
    """The threshold is arithmetic, not taste: below it the p95 IS the maximum."""

    for count in range(1, MIN_SAMPLES_FOR_P95):
        values = [float(value) for value in range(count)]
        assert percentile_ms(values, 0.95) == max(values), count

    boundary = [float(value) for value in range(MIN_SAMPLES_FOR_P95)]
    assert percentile_ms(boundary, 0.95) != max(boundary), (
        "MIN_SAMPLES_FOR_P95 must be the first count where a p95 carries tail information"
    )


@pytest.mark.parametrize(
    ("sample_count", "expected_basis"),
    [
        (0, "declared"),
        (1, "max_observed"),
        (MIN_SAMPLES_FOR_P95 - 1, "max_observed"),
        (MIN_SAMPLES_FOR_P95, "p95"),
        (MIN_SAMPLES_FOR_P95 + 5, "p95"),
    ],
)
def test_budget_basis_names_what_the_ceiling_actually_rests_on(
    sample_count: int, expected_basis: str
) -> None:
    assert budget_basis_for(sample_count) == expected_basis


def test_no_p95_is_published_for_a_lane_that_cannot_support_one() -> None:
    """Forbidden closure: publishing a percentile from a sample count that cannot support it."""

    derived = derive_timing_budget_lanes(_salvaged_records())

    assert derived
    for lane in derived:
        if len(lane.samples_ms) < MIN_SAMPLES_FOR_P95:
            assert lane.published_p95_ms is None, lane.timing_key
        if lane.samples_ms:
            assert lane.max_observed_ms == max(lane.samples_ms)
        else:
            assert lane.budget_basis == "declared"
            assert lane.max_observed_ms is None


def test_committed_catalog_publishes_no_p95_it_cannot_support() -> None:
    """Publish no percentile for either unmeasured or sub-p95 catalog lanes."""

    catalog = load_timing_budget_catalog()

    for lane in catalog:
        if not lane.samples_ms:
            assert lane.measured_p95_ms is None, lane.timing_key
            assert lane.recommended_timeout_ms is None, lane.timing_key
            assert lane.published_p95_ms is None, lane.timing_key
            assert lane.budget_basis == "declared", lane.timing_key
            continue
        assert lane.measured_p95_ms == max(lane.samples_ms), lane.timing_key
        if len(lane.samples_ms) < MIN_SAMPLES_FOR_P95:
            assert lane.published_p95_ms is None
            assert lane.budget_basis == "max_observed"


def test_report_labels_a_sub_threshold_ceiling_as_a_maximum_not_a_p95(tmp_path: Path) -> None:
    """A reader must be able to tell a percentile from a maximum at the point of use."""

    from tools.cli import _render_timing_text, _summary_payload

    log = tmp_path / "timing.jsonl"
    log.write_text(
        "".join(
            json.loads(line)["raw"] + "\n"
            for line in SALVAGED_TIMING_RECORDS.read_text(encoding="utf-8").splitlines()
        ),
        encoding="utf-8",
    )
    payload = _summary_payload(5, log, include_unmeasured=True)
    rendered = _render_timing_text(payload)

    assert payload["min_samples_for_p95"] == MIN_SAMPLES_FOR_P95
    assert payload["lanes_publishing_a_p95"] == 0, "no lane currently has enough samples"
    assert "too few for a p95" in rendered
    for lane in payload["lane_summaries"]:
        assert lane["budget_basis"] in {"p95", "max_observed", "declared"}
        if lane["budget_basis"] != "p95":
            assert lane["published_p95_ms"] is None


def test_every_gy_validator_persists_timing_at_its_own_entry_point() -> None:
    """The invocation contract: plans call these scripts directly and must keep doing so."""

    scripts = sorted(VALIDATION_ROOT.glob("check_layer3_gy_*.py"))
    assert scripts, "the GY validator surface must not be empty"

    for script in scripts:
        source = script.read_text(encoding="utf-8")
        assert "run_timed_entrypoint" in source, script.name

    # None of them are registered as tools.cli commands, so nothing may require that path.
    registry_source = (REPO_ROOT / "tools" / "cli.py").read_text(encoding="utf-8")
    assert "check_layer3_gy" not in registry_source
