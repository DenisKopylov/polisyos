"""Reconcile observed pytest phases with selected source-file candidates."""

from __future__ import annotations

import hashlib
import re
import stat
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any


def _pytest_relative_node_path(node_id: str, repo_root: Path) -> str | None:
    """Map a pytest node ID to its source file without consuming parameter suffixes."""
    source_text = node_id.split("::", maxsplit=1)[0]
    if not source_text:
        return None
    source = Path(source_text)
    if source.is_absolute():
        try:
            source_text = source.resolve(strict=False).relative_to(repo_root).as_posix()
        except ValueError:
            return None
    else:
        relative = PurePosixPath(source_text)
        if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
            return None
        source_text = relative.as_posix()
    return source_text


def _pytest_string_list(value: object, *, field: str, issues: list[str]) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        issues.append(f"invalid_or_missing_{field}")
        return []
    return list(value)


def _pytest_file_digest(path: Path, repo_root: Path) -> tuple[str | None, str]:
    """Hash one candidate file while keeping unresolved paths explicit."""
    try:
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError):
        return None, "unreadable"
    if not resolved.is_relative_to(repo_root):
        return None, "outside_root"
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "unreadable"
    if stat.S_ISLNK(mode):
        return None, "symlink_not_read"
    if not stat.S_ISREG(mode):
        return None, "not_a_regular_file"
    try:
        with path.open("rb") as stream:
            return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest(), "read"
    except OSError:
        return None, "unreadable"


def build_pytest_attempt_inventory_rows(
    *,
    root: Path,
    attempt: Mapping[str, Any],
    collection: Mapping[str, Any],
    phases: Mapping[str, Any] | None,
    test_file_pattern: re.Pattern[str],
    full_tree: bool = False,
    candidate_paths: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Project one diagnostic pytest attempt onto exact test-file paths.

    Args:
        root: Product repository root.
        attempt: Parent attempt identity and exact selected file paths.
        collection: Child collector records before and after selection.
        phases: Child setup, call, and teardown records, if available.
        full_tree: Include and hash every candidate from the committed HEAD tree.

    Returns:
        Path rows containing observed IDs, phase records, source digests, and
        explicit collection or measurement gaps. States describe observations
        and never certify test or gate success.

    Raises:
        ValueError: If the selected file list is malformed.
        RuntimeError: If full-tree selection cannot read Git.
    """
    repo_root = root.resolve(strict=True)
    if not repo_root.is_dir():
        raise ValueError(f"pytest inventory root is not a directory: {repo_root}")

    selected_value = attempt.get("selected")
    if not isinstance(selected_value, list) or any(
        not isinstance(path, str) for path in selected_value
    ):
        raise ValueError("pytest attempt selected paths must be a string list")
    selected_paths: list[str] = []
    for source_text in selected_value:
        relative = PurePosixPath(source_text)
        if (
            relative.is_absolute()
            or not relative.parts
            or relative.parts[0] != "tests"
            or any(part in {"", ".", ".."} for part in relative.parts)
            or relative.as_posix() != source_text
        ):
            raise ValueError(f"pytest attempt path is not product-relative: {source_text}")
        selected_paths.append(relative.as_posix())
    if len(selected_paths) != len(set(selected_paths)):
        raise ValueError("pytest attempt selected paths must be unique")

    common_issues: list[str] = []
    attempt_id = attempt.get("attempt_id")
    if not isinstance(attempt_id, str) or not attempt_id:
        common_issues.append("missing_attempt_id")
    for field in ("profile", "job"):
        if not isinstance(attempt.get(field), str) or not attempt[field]:
            common_issues.append(f"missing_{field}")
    repeat = attempt.get("repeat")
    if isinstance(repeat, bool) or not isinstance(repeat, int) or repeat < 1:
        common_issues.append("invalid_repeat")

    collected = _pytest_string_list(
        collection.get("collected"), field="collected", issues=common_issues
    )
    selected_nodes = _pytest_string_list(
        collection.get("selected"), field="selected_node_ids", issues=common_issues
    )
    deselected_nodes = _pytest_string_list(
        collection.get("deselected"), field="deselected_node_ids", issues=common_issues
    )
    reports_value = collection.get("collection_reports")
    if not isinstance(reports_value, list) or any(
        not isinstance(report, Mapping) for report in reports_value
    ):
        common_issues.append("invalid_or_missing_collection_reports")
        collection_reports: list[Mapping[str, Any]] = []
    else:
        collection_reports = list(reports_value)

    raw_candidate_paths = collection.get("candidate_paths")
    candidate_path_rows: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    candidate_path_order: list[str] = []
    if not isinstance(raw_candidate_paths, list):
        common_issues.append("invalid_or_missing_candidate_paths")
    else:
        for candidate_row in raw_candidate_paths:
            if not isinstance(candidate_row, Mapping):
                common_issues.append("invalid_candidate_path_row")
                continue
            raw_path = candidate_row.get("path")
            if not isinstance(raw_path, str):
                common_issues.append("invalid_candidate_path")
                continue
            relative = PurePosixPath(raw_path)
            if (
                relative.is_absolute()
                or not relative.parts
                or relative.parts[0] != "tests"
                or any(part in {"", ".", ".."} for part in relative.parts)
                or relative.as_posix() != raw_path
            ):
                common_issues.append("candidate_path_not_product_relative")
                continue
            path = relative.as_posix()
            candidate_path_order.append(path)
            candidate_path_rows[path].append(candidate_row)
        if candidate_path_order != selected_paths:
            common_issues.append("candidate_path_selection_mismatch")

    raw_collection_errors = collection.get("errors")
    if not isinstance(raw_collection_errors, list) or any(
        not isinstance(error, Mapping) for error in raw_collection_errors
    ):
        common_issues.append("invalid_or_missing_collection_errors")
        collection_observer_errors: list[Mapping[str, Any]] = []
    else:
        collection_observer_errors = list(raw_collection_errors)
        if collection_observer_errors:
            common_issues.append("collection_observer_error")
    if collection.get("selector_reconciliation") != "complete":
        common_issues.append("selector_reconciliation_incomplete")
    if collection.get("attempt_id") != attempt_id:
        common_issues.append("collection_attempt_id_mismatch")
    if Counter(collected) != Counter(selected_nodes + deselected_nodes):
        common_issues.append("collection_node_partition_mismatch")
    collection_status = collection.get("collection_status")
    if collection_status not in {"collection_error", "empty_collection", "collected"}:
        common_issues.append("invalid_or_missing_collection_status")
    else:
        has_collection_failure = any(
            str(report.get("outcome", "")).lower() in {"failed", "error"}
            for report in collection_reports
        )
        if (collection_status == "collection_error") != has_collection_failure:
            common_issues.append("collection_status_failure_mismatch")
        if (collection_status == "empty_collection" and collected) or (
            collection_status == "collected" and not collected
        ):
            common_issues.append("collection_status_empty_mismatch")

    phase_issues: list[str] = []
    phase_reports: list[Mapping[str, Any]] | None = None
    if phases is None:
        phase_status = "missing"
    else:
        phase_status = "available"
        phase_observer_errors = []
        if phases.get("attempt_id") != attempt_id:
            phase_issues.append("phase_attempt_id_mismatch")
        raw_phase_errors = phases.get("errors")
        if not isinstance(raw_phase_errors, list) or any(
            not isinstance(error, Mapping) for error in raw_phase_errors
        ):
            phase_issues.append("invalid_or_missing_phase_errors")
            phase_observer_errors: list[Mapping[str, Any]] = []
        else:
            phase_observer_errors = list(raw_phase_errors)
            if phase_observer_errors:
                phase_issues.append("phase_observer_error")
        raw_collection_errors = phases.get("collection_errors")
        if not isinstance(raw_collection_errors, list) or any(
            not isinstance(error, Mapping) for error in raw_collection_errors
        ):
            phase_issues.append("invalid_or_missing_phase_collection_errors")
        elif raw_collection_errors:
            common_issues.append("collection_observer_error")
        phase_value = phases.get("phase_reports")
        if not isinstance(phase_value, list) or any(
            not isinstance(report, Mapping) for report in phase_value
        ):
            phase_issues.append("invalid_or_missing_phase_reports")
            phase_reports = []
        else:
            phase_reports = list(phase_value)

    if full_tree and candidate_paths is None:
        raise ValueError("full-tree pytest inventory requires committed candidate paths")
    selected_candidates = list(candidate_paths) if full_tree else []
    candidate_set = set(selected_candidates)
    observed_paths: set[str] = set()
    unmapped_node_ids: list[str] = []
    all_node_ids = [*collected, *selected_nodes, *deselected_nodes]
    unmapped_collection_reports: list[Mapping[str, Any]] = []
    scope_collection_reports: list[Mapping[str, Any]] = []
    if phase_reports is not None:
        for report in phase_reports:
            value = report.get("node_id")
            if not isinstance(value, str):
                phase_issues.append("phase_node_id_missing")
                continue
            all_node_ids.append(value)
    for report in collection_reports:
        value = report.get("node_id")
        if value == "" and str(report.get("outcome", "")).lower() == "passed":
            scope_collection_reports.append(report)
            continue
        if not isinstance(value, str):
            unmapped_collection_reports.append(report)
            continue
        relative_path = _pytest_relative_node_path(value, repo_root)
        if relative_path is None or not relative_path.endswith(".py"):
            unmapped_collection_reports.append(report)
            continue
        observed_paths.add(relative_path)
    for node_id in all_node_ids:
        relative_path = _pytest_relative_node_path(node_id, repo_root)
        if relative_path is None:
            unmapped_node_ids.append(node_id)
        else:
            observed_paths.add(relative_path)

    row_paths = set(selected_candidates)
    row_paths.update(selected_paths)
    row_paths.update(observed_paths)
    row_paths.update(candidate_path_rows)
    output: list[dict[str, Any]] = []
    selected_set = set(selected_paths)

    for relative_path in sorted(row_paths):
        candidate = (
            relative_path in candidate_set
            if full_tree
            else relative_path.startswith("tests/")
            and test_file_pattern.match(PurePosixPath(relative_path).name) is not None
        )
        source_sha256: str | None = None
        source_status = "not_read"
        if (
            (full_tree and candidate)
            or relative_path in selected_set
            or relative_path in observed_paths
        ):
            source_sha256, source_status = _pytest_file_digest(repo_root / relative_path, repo_root)

        def for_path(items: list[str], path: str = relative_path) -> list[str]:
            return [item for item in items if _pytest_relative_node_path(item, repo_root) == path]

        node_ids = for_path(collected)
        retained = for_path(selected_nodes)
        deselected = for_path(deselected_nodes)
        path_collection_reports = [
            dict(report)
            for report in collection_reports
            if isinstance(report.get("node_id"), str)
            and _pytest_relative_node_path(str(report["node_id"]), repo_root) == relative_path
        ]
        selected_for_path = relative_path in selected_set
        path_issues: list[str] = []
        if full_tree and selected_for_path and not candidate:
            path_issues.append("selected_path_not_in_committed_tree")
        path_candidate_rows = candidate_path_rows.get(relative_path, [])
        if selected_for_path and not path_candidate_rows:
            path_issues.append("candidate_path_witness_missing")
        elif len(path_candidate_rows) > 1:
            path_issues.append("candidate_path_witness_duplicate")
        if path_candidate_rows and not selected_for_path:
            path_issues.append("candidate_path_not_selected")

        child_source_status: Any = None
        child_source_sha256: Any = None
        child_source_bytes: Any = None
        child_collected_node_ids: list[str] | None = None
        child_selected_node_ids: list[str] | None = None
        if len(path_candidate_rows) == 1:
            child_row = path_candidate_rows[0]
            child_source_status = child_row.get("source_status")
            child_source_sha256 = child_row.get("source_sha256")
            child_source_bytes = child_row.get("source_bytes")
            if child_source_status != "read":
                path_issues.append("candidate_source_not_read")
            if not isinstance(child_source_sha256, str) or not re.fullmatch(
                r"sha256:[0-9a-f]{64}", child_source_sha256
            ):
                path_issues.append("candidate_source_sha256_invalid")
            elif source_sha256 is None:
                path_issues.append("parent_source_digest_unavailable")
            elif child_source_sha256 != source_sha256:
                path_issues.append("candidate_source_sha256_changed")
            if (
                isinstance(child_source_bytes, bool)
                or not isinstance(child_source_bytes, int)
                or child_source_bytes < 0
            ):
                path_issues.append("candidate_source_bytes_invalid")
            child_collected_node_ids = _pytest_string_list(
                child_row.get("collected_node_ids"),
                field="candidate_collected_node_ids",
                issues=path_issues,
            )
            child_selected_node_ids = _pytest_string_list(
                child_row.get("selected_node_ids"),
                field="candidate_selected_node_ids",
                issues=path_issues,
            )
            if child_collected_node_ids != node_ids:
                path_issues.append("candidate_collected_node_ids_mismatch")
            if child_selected_node_ids != retained:
                path_issues.append("candidate_selected_node_ids_mismatch")

        path_phase_reports = (
            None
            if phase_reports is None
            else [
                dict(report)
                for report in phase_reports
                if isinstance(report.get("node_id"), str)
                and _pytest_relative_node_path(str(report["node_id"]), repo_root) == relative_path
            ]
        )
        issues = [*common_issues, *phase_issues, *path_issues]
        if len(node_ids) != len(set(node_ids)):
            issues.append("duplicate_collected_node_id")
        if len(retained) != len(set(retained)):
            issues.append("duplicate_selected_node_id")
        if len(deselected) != len(set(deselected)):
            issues.append("duplicate_deselected_node_id")
        collection_outcomes = {
            str(report.get("outcome", "")).lower() for report in path_collection_reports
        }
        collection_error = bool(collection_outcomes & {"failed", "error"})
        collection_skipped = "skipped" in collection_outcomes
        phase_by_node: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        if path_phase_reports is not None:
            for report in path_phase_reports:
                node_id = report.get("node_id")
                if isinstance(node_id, str):
                    phase_by_node[node_id].append(report)
                    if node_id not in selected_nodes:
                        issues.append("phase_without_selected_node")
        for node_reports in phase_by_node.values():
            phases_seen = [str(report.get("when", "")) for report in node_reports]
            if len(phases_seen) != len(set(phases_seen)):
                issues.append("duplicate_node_phase")

        if issues:
            node_state = "unresolved"
        elif collection_error:
            node_state = "collection_error"
        elif collection_skipped and not node_ids:
            node_state = "collection_skipped"
        elif not selected_for_path:
            node_state = "unselected_observed" if node_ids or path_collection_reports else "unrun"
        elif not node_ids:
            node_state = "empty"
        elif not retained:
            node_state = "deselected" if deselected else "empty"
        elif path_phase_reports is None:
            node_state = "phase_observer_missing"
        elif not path_phase_reports:
            node_state = "collected_no_body"
        else:
            node_state = "partially_executed"
            every_node_observed = True
            for node_id in retained:
                node_reports = phase_by_node.get(node_id, [])
                by_phase = {str(report.get("when", "")): report for report in node_reports}
                setup = by_phase.get("setup")
                if setup is None:
                    every_node_observed = False
                    continue
                expected_phases = {"setup", "teardown"}
                if str(setup.get("outcome", "")) == "passed":
                    expected_phases.add("call")
                if not expected_phases.issubset(by_phase):
                    every_node_observed = False
            if every_node_observed:
                node_state = "phases_observed"

        output.append(
            {
                "schema": "policyos.pytest_file_attempt_inventory.v1",
                "attempt_id": attempt_id,
                "profile": attempt.get("profile"),
                "job": attempt.get("job"),
                "repeat": attempt.get("repeat"),
                "selector_scope": "committed_head" if full_tree else "selected_slice",
                "collection_status": collection_status,
                "path": relative_path,
                "static_candidate": bool(candidate),
                "selected_path": selected_for_path,
                "source_sha256": source_sha256,
                "source_read_status": source_status,
                "child_source_status": child_source_status,
                "child_source_sha256": child_source_sha256,
                "child_source_bytes": child_source_bytes,
                "child_collected_node_ids": child_collected_node_ids,
                "child_selected_node_ids": child_selected_node_ids,
                "node_ids": node_ids,
                "selected_node_ids": retained,
                "deselected_node_ids": deselected,
                "collection_reports": path_collection_reports,
                "collection_observer_errors": [dict(error) for error in collection_observer_errors],
                "selector_reconciliation": collection.get("selector_reconciliation"),
                "scope_collection_reports": [dict(report) for report in scope_collection_reports],
                "phase_status": phase_status,
                "phase_reports": path_phase_reports,
                "phase_observer_errors": (
                    None if phases is None else [dict(error) for error in phase_observer_errors]
                ),
                "node_state": node_state,
                "integrity_issues": sorted(set(issues)),
                "unresolved_by_construction": [
                    "Non-Python inputs and loaded dependencies need separate witnesses.",
                    "The default filename selector may differ from child pytest configuration.",
                    "Observed phases do not establish semantic correctness or gate eligibility.",
                ],
            }
        )

    scope_issues = [*common_issues, *phase_issues]
    if unmapped_node_ids:
        scope_issues.append("node_path_outside_or_unresolvable")
    if unmapped_collection_reports:
        scope_issues.append("collection_report_not_bound_to_file")
    if unmapped_node_ids or unmapped_collection_reports or (not output and scope_issues):
        output.append(
            {
                "schema": "policyos.pytest_file_attempt_inventory.v1",
                "attempt_id": attempt_id,
                "profile": attempt.get("profile"),
                "job": attempt.get("job"),
                "repeat": attempt.get("repeat"),
                "selector_scope": "committed_head" if full_tree else "selected_slice",
                "collection_status": collection_status,
                "path": None,
                "static_candidate": False,
                "selected_path": False,
                "source_sha256": None,
                "source_read_status": "unmapped",
                "child_source_status": None,
                "child_source_sha256": None,
                "child_source_bytes": None,
                "child_collected_node_ids": None,
                "child_selected_node_ids": None,
                "node_ids": unmapped_node_ids,
                "selected_node_ids": [],
                "deselected_node_ids": [],
                "collection_reports": [dict(report) for report in unmapped_collection_reports],
                "collection_observer_errors": [dict(error) for error in collection_observer_errors],
                "selector_reconciliation": collection.get("selector_reconciliation"),
                "scope_collection_reports": [dict(report) for report in scope_collection_reports],
                "phase_status": phase_status,
                "phase_reports": [],
                "phase_observer_errors": (
                    None if phases is None else [dict(error) for error in phase_observer_errors]
                ),
                "node_state": (
                    "unresolved_path" if unmapped_node_ids else "unresolved_collection_scope"
                ),
                "integrity_issues": [
                    "node_path_outside_or_unresolvable"
                    if unmapped_node_ids
                    else "collection_report_not_bound_to_file"
                ],
                "unresolved_by_construction": [
                    "A pytest node ID could not be bound to a product-relative source path."
                ],
            }
        )
    return output
