"""Deterministic summaries of replayed pytest diagnostic attempts."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any

_SCHEMA = "policyos.pytest.diagnostic_summary.v1"
_RECORD = "policyos.pytest.diagnostic_attempt_summary.v1"
_CODE = re.compile(r"[a-z][a-z0-9_.:-]{0,127}\Z")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}\Z")
_SHA = re.compile(r"sha256:[0-9a-f]{64}\Z")
_PHASES = {"setup", "call", "teardown"}
_OUTCOMES = {"passed", "failed", "skipped", "xpassed"}
_EVIDENCE = (
    "attempt.json",
    "collection.json",
    "phases.json",
    "process/result.json",
    "preflight.json",
)
_RECORD_KEYS = {
    "schema_version",
    "attempt_id",
    "profile",
    "job",
    "repeat",
    "selected_files",
    "selectors",
    "status",
    "unrun_reason",
    "problems",
    "nodes",
    "phase_status",
    "phase_reports",
    "messages",
    "source_identity",
}


def _mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be an object")
    return value


def _text(value: object, label: str, limit: int = 2048) -> str:
    if not isinstance(value, str) or not value or len(value) > limit:
        raise ValueError(f"{label} must be a bounded non-empty string")
    if any(char in value for char in ("\x00", "\r", "\n")):
        raise ValueError(f"{label} contains a control character")
    return value


def _code(value: object, label: str) -> str:
    if not isinstance(value, str) or not _CODE.fullmatch(value):
        raise ValueError(f"{label} must be a lower-case code")
    return value


def _id(value: object, label: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError(f"{label} must be a bounded identifier")
    return value


def _sha(value: object, label: str) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise ValueError(f"{label} must be a sha256 digest")
    return value


def _seq(value: object, label: str, *, unique: bool = True) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise ValueError(f"{label} must be a sequence")
    if len(value) > 2_000_000:
        raise ValueError(f"{label} exceeds its row bound")
    result = [_text(item, label) for item in value]
    if unique and len(result) != len(set(result)):
        raise ValueError(f"{label} contains duplicates")
    return result


def _path(value: object, label: str) -> str:
    text = _text(value, label)
    path = PurePosixPath(text)
    if (
        path.is_absolute()
        or not path.parts
        or ".." in path.parts
        or path.as_posix() != text
        or "\\" in text
    ):
        raise ValueError(f"{label} must be a normalized relative path")
    return text


def _nodes(value: object, files: Sequence[str], label: str) -> dict[str, str]:
    result: dict[str, str] = {}
    values = _mapping(value, label)
    if len(values) > 1_000_000:
        raise ValueError(f"{label} exceeds its node bound")
    for raw_node, raw_status in values.items():
        node = _text(raw_node, label + " node")
        if node.partition("::")[0] not in files:
            raise ValueError(f"{label} contains a node outside selected files")
        result[node] = _code(raw_status, label + " status")
    return dict(sorted(result.items()))


def _phase_rows(value: object, nodes: set[str]) -> list[dict[str, str]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise ValueError("phase reports must be a sequence")
    if len(value) > 2_000_000:
        raise ValueError("phase reports exceed their bound")
    rows: list[dict[str, str]] = []
    for raw in value:
        row = _mapping(raw, "phase report")
        node = _text(row.get("node_id"), "phase node")
        phase, outcome = row.get("when"), row.get("outcome")
        if node not in nodes or phase not in _PHASES or outcome not in _OUTCOMES:
            raise ValueError("phase report has an unbound node or unsupported outcome")
        rows.append({"node_id": node, "when": str(phase), "outcome": str(outcome)})
    return rows


def _message_rows(value: object, nodes: set[str]) -> list[dict[str, str | None]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise ValueError("messages must be a sequence")
    if len(value) > 1_000_000:
        raise ValueError("message rows exceed their bound")
    rows: list[dict[str, str | None]] = []
    for raw in value:
        row = _mapping(raw, "message")
        if set(row) - {"message_id", "category", "cause_status", "node_id"}:
            raise ValueError("message contains a field outside the code-only contract")
        node = None if row.get("node_id") is None else _text(row["node_id"], "message node")
        if node is not None and node not in nodes:
            raise ValueError("message references a node outside the attempt")
        rows.append(
            {
                "message_id": _id(row.get("message_id"), "message ID"),
                "category": _code(row.get("category"), "message category"),
                "cause_status": _code(row.get("cause_status"), "message cause"),
                "node_id": node,
            }
        )
    return sorted(rows, key=_canonical)


def _canonical(value: object) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _hash(value: object) -> str:
    return "sha256:" + hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def record_from_observation(
    attempt: Mapping[str, object],
    observation: Mapping[str, object],
    phases: Mapping[str, object] | None,
    *,
    messages: Sequence[Mapping[str, object]] = (),
) -> dict[str, Any]:
    """Project a previously replayed attempt without phase reason text.

    Call replay_attempt on the artifact directory first. The projection checks
    cross-links again and admits only code-valued message metadata.
    """
    attempt_id = _id(attempt.get("attempt_id"), "attempt ID")
    if observation.get("attempt_id") != attempt_id:
        raise ValueError("observation belongs to another attempt")
    profile, job = _code(attempt.get("profile"), "profile"), _code(attempt.get("job"), "job")
    repeat = attempt.get("repeat")
    if not isinstance(repeat, int) or isinstance(repeat, bool) or repeat < 1:
        raise ValueError("repeat must be positive")
    files = [
        _path(item, "selected file") for item in _seq(attempt.get("selected"), "selected files")
    ]
    selectors = _seq(attempt.get("selectors"), "selectors")
    if (
        not files
        or not selectors
        or any(item.partition("::")[0] not in files for item in selectors)
    ):
        raise ValueError("attempt selectors differ from its selected files")
    if any(
        observation.get(key) != value
        for key, value in (
            ("profile", profile),
            ("job", job),
            ("repeat", repeat),
            ("selected", files),
        )
    ):
        raise ValueError("attempt and observation scopes differ")
    status = _code(observation.get("status"), "attempt status")
    unrun = observation.get("unrun_reason")
    unrun_reason = None if unrun is None else _code(unrun, "unrun reason")
    raw_problems = observation.get("problems")
    if not isinstance(raw_problems, Sequence) or isinstance(raw_problems, (str, bytes, bytearray)):
        raise ValueError("problems must be a sequence")
    if any(not isinstance(item, str) for item in raw_problems):
        raise ValueError("problems must be code-valued")
    problems = sorted({_code(item.split(":", 1)[0], "problem code") for item in raw_problems})
    nodes = _nodes(observation.get("nodes"), files, "nodes")
    parent = _mapping(attempt.get("parent_identity"), "parent identity")
    identity = _sha(parent.get("identity_sha256"), "parent identity")
    witness = _mapping(attempt.get("input_witness"), "input witness")
    if witness.get("identity_sha256") != identity:
        raise ValueError("attempt input witness differs")
    raw_sources = observation.get("sources")
    sources = {} if raw_sources is None else _mapping(raw_sources, "observation sources")
    evidence = {
        name: None if sources.get(name) is None else _sha(sources[name], name + " source")
        for name in _EVIDENCE[:-1]
    }
    preflight = attempt.get("preflight_sha256")
    if observation.get("preflight_sha256") != preflight:
        raise ValueError("attempt and observation preflight bindings differ")
    evidence["preflight.json"] = None if preflight is None else _sha(preflight, "preflight source")
    phase_status, phase_reports = "missing", []
    if phases is None:
        if evidence["phases.json"] is not None:
            raise ValueError("available phase artifact was omitted")
    else:
        if evidence["phases.json"] is None:
            raise ValueError("phase artifact is not bound by the observation")
        if (
            phases.get("attempt_id") != attempt_id
            or phases.get("attempt_sha256") != evidence["attempt.json"]
        ):
            raise ValueError("phase artifact belongs to another attempt")
        if phases.get("collection_sha256") != evidence["collection.json"]:
            raise ValueError("phase artifact does not bind selected collection")
        phase_reports, phase_status = (
            _phase_rows(phases.get("phase_reports"), set(nodes)),
            "observed",
        )
    return {
        "schema_version": _RECORD,
        "attempt_id": attempt_id,
        "profile": profile,
        "job": job,
        "repeat": repeat,
        "selected_files": files,
        "selectors": selectors,
        "status": status,
        "unrun_reason": unrun_reason,
        "problems": problems,
        "nodes": nodes,
        "phase_status": phase_status,
        "phase_reports": phase_reports,
        "messages": _message_rows(messages, set(nodes)),
        "source_identity": {"identity_sha256": identity, "evidence_sha256": evidence},
    }


def _normalize(record: Mapping[str, object]) -> dict[str, Any]:
    if set(record) != _RECORD_KEYS or record.get("schema_version") != _RECORD:
        raise ValueError("unsupported or incomplete attempt summary row")
    attempt_id = _id(record.get("attempt_id"), "attempt ID")
    profile, job = _code(record.get("profile"), "profile"), _code(record.get("job"), "job")
    repeat = record.get("repeat")
    if not isinstance(repeat, int) or isinstance(repeat, bool) or repeat < 1:
        raise ValueError("repeat must be positive")
    files = [
        _path(item, "selected file")
        for item in _seq(record.get("selected_files"), "selected files")
    ]
    selectors = _seq(record.get("selectors"), "selectors")
    if (
        not files
        or not selectors
        or any(item.partition("::")[0] not in files for item in selectors)
    ):
        raise ValueError("invalid selected scope")
    nodes = _nodes(record.get("nodes"), files, "nodes")
    status = _code(record.get("status"), "attempt status")
    raw_unrun = record.get("unrun_reason")
    unrun = None if raw_unrun is None else _code(raw_unrun, "unrun reason")
    problems = sorted(
        {_code(item, "problem") for item in _seq(record.get("problems"), "problems", unique=False)}
    )
    phase_status = _code(record.get("phase_status"), "phase status")
    if phase_status not in {"observed", "missing"}:
        raise ValueError("invalid phase status")
    phases = _phase_rows(record.get("phase_reports"), set(nodes))
    if phase_status == "missing" and phases:
        raise ValueError("missing phase stream contains rows")
    messages = _message_rows(record.get("messages"), set(nodes))
    source_raw = record.get("source_identity")
    source: dict[str, object] | None = None
    if source_raw is not None:
        item = _mapping(source_raw, "source identity")
        if set(item) != {"identity_sha256", "evidence_sha256"}:
            raise ValueError("invalid source identity")
        evidence = _mapping(item.get("evidence_sha256"), "evidence hashes")
        if set(evidence) != set(_EVIDENCE):
            raise ValueError("incomplete source hash inventory")
        source = {
            "identity_sha256": _sha(item.get("identity_sha256"), "identity hash"),
            "evidence_sha256": {
                key: None if evidence[key] is None else _sha(evidence[key], key + " hash")
                for key in _EVIDENCE
            },
        }
    return {
        "schema_version": _RECORD,
        "attempt_id": attempt_id,
        "profile": profile,
        "job": job,
        "repeat": repeat,
        "selected_files": files,
        "selectors": selectors,
        "status": status,
        "unrun_reason": unrun,
        "problems": problems,
        "nodes": nodes,
        "phase_status": phase_status,
        "phase_reports": phases,
        "messages": messages,
        "source_identity": source,
    }


def summarize_attempts(
    attempts: Sequence[Mapping[str, object]],
    *,
    expected_attempt_ids: Sequence[str],
) -> dict[str, Any]:
    """Recompute counts and conflicts relative only to explicit expected IDs.

    A complete summary covers the requested receipts without conflicts. It can
    include failures and unrun attempts and grants no execution or release approval.
    """
    if not isinstance(attempts, Sequence) or isinstance(attempts, (str, bytes, bytearray)):
        raise ValueError("attempts must be a sequence")
    if len(attempts) > 100_000:
        raise ValueError("attempt list exceeds its bound")
    expected = sorted(
        _id(item, "expected attempt ID") for item in _seq(expected_attempt_ids, "expected IDs")
    )
    records = sorted((_normalize(_mapping(row, "attempt row")) for row in attempts), key=_canonical)
    if sum(len(row["nodes"]) for row in records) > 1_000_000:
        raise ValueError("node rows exceed their bound")
    if sum(len(row["phase_reports"]) for row in records) > 2_000_000:
        raise ValueError("phase rows exceed their bound")
    by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in records:
        by_id[str(row["attempt_id"])].append(row)
    actual, expected_set = set(by_id), set(expected)
    missing, extra = sorted(expected_set - actual), sorted(actual - expected_set)
    attempts_out: list[dict[str, object]] = []
    attempt_statuses: dict[str, int] = defaultdict(int)
    unrun_reasons: dict[str, int] = defaultdict(int)
    conflicts: list[dict[str, object]] = []
    profiles: set[str] = set()
    job_names: set[str] = set()
    profile_jobs: set[tuple[str, str]] = set()
    repeats: set[tuple[str, str, int]] = set()
    stable_status: dict[str, str] = {}
    for attempt_id, rows in sorted(by_id.items()):
        cores = {
            _canonical({key: value for key, value in row.items() if key != "messages"})
            for row in rows
        }
        statuses = sorted({str(row["status"]) for row in rows})
        conflict = len(cores) > 1 or len(statuses) > 1
        stable_status[attempt_id] = "conflicting" if conflict else statuses[0]
        if conflict:
            conflicts.append(
                {"kind": "attempt_record", "attempt_id": attempt_id, "variants": len(cores)}
            )
        profiles.update(str(row["profile"]) for row in rows)
        job_names.update(str(row["job"]) for row in rows)
        profile_jobs.update((str(row["profile"]), str(row["job"])) for row in rows)
        repeats.update((str(row["profile"]), str(row["job"]), int(row["repeat"])) for row in rows)
        selected = sorted({str(path) for row in rows for path in row["selected_files"]})
        selectors = sorted({str(item) for row in rows for item in row["selectors"]})
        reasons = sorted(
            {str(row["unrun_reason"]) for row in rows if row["unrun_reason"] is not None}
        )
        attempt_statuses[stable_status[attempt_id]] += 1
        if stable_status[attempt_id] == "unrun" or any(row["status"] == "unrun" for row in rows):
            for reason in reasons or ["unknown"]:
                unrun_reasons[reason] += 1
        attempts_out.append(
            {
                "attempt_id": attempt_id,
                "profiles": sorted({str(row["profile"]) for row in rows}),
                "jobs": sorted({str(row["job"]) for row in rows}),
                "repeats": sorted({int(row["repeat"]) for row in rows}),
                "selected_files": selected,
                "selectors": selectors,
                "statuses": statuses,
                "status": stable_status[attempt_id],
                "unrun_reasons": reasons,
                "problems": sorted({str(problem) for row in rows for problem in row["problems"]}),
            }
        )

    node_states: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    node_attempts: dict[str, set[str]] = defaultdict(set)
    files: set[str] = set()
    phase_events: set[tuple[str, str, str, str]] = set()
    phase_by_node: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    phase_rows = 0
    for row in records:
        attempt_id = str(row["attempt_id"])
        files.update(str(path) for path in row["selected_files"])
        for node, state in row["nodes"].items():
            node_states[str(node)][attempt_id].add(str(state))
            node_attempts[str(node)].add(attempt_id)
        for event in row["phase_reports"]:
            phase_rows += 1
            node, phase, outcome = str(event["node_id"]), str(event["when"]), str(event["outcome"])
            phase_events.add((attempt_id, node, phase, outcome))
            phase_by_node[(attempt_id, node, phase)].add(outcome)
    node_items: list[dict[str, object]] = []
    node_counts: dict[str, int] = defaultdict(int)
    node_conflicts: list[dict[str, object]] = []
    for node, attempts_by_id in sorted(node_states.items()):
        statuses = sorted({status for states in attempts_by_id.values() for status in states})
        outcome = statuses[0] if len(statuses) == 1 else "mixed"
        node_counts[outcome] += 1
        node_items.append(
            {
                "node_id": node,
                "file": node.partition("::")[0],
                "statuses": statuses,
                "attempt_ids": sorted(node_attempts[node]),
                "status": outcome,
            }
        )
        for attempt_id, states in sorted(attempts_by_id.items()):
            if len(states) > 1:
                node_conflicts.append(
                    {"attempt_id": attempt_id, "node_id": node, "statuses": sorted(states)}
                )
    phase_conflicts = [
        {"attempt_id": key[0], "node_id": key[1], "phase": key[2], "outcomes": sorted(values)}
        for key, values in sorted(phase_by_node.items())
        if len(values) > 1
    ]
    unique_phase_events = len(phase_events)

    message_rows = [
        (str(row["attempt_id"]), message) for row in records for message in row["messages"]
    ]
    row_keys = {
        (
            attempt_id,
            str(message["message_id"]),
            str(message["category"]),
            str(message["cause_status"]),
            message["node_id"],
        )
        for attempt_id, message in message_rows
    }
    edges = {
        (attempt_id, str(message["message_id"]), message["node_id"])
        for attempt_id, message in message_rows
    }
    attempt_edges = {(attempt_id, message_id) for attempt_id, message_id, _node in edges}
    message_meta: dict[str, dict[str, set[str]]] = defaultdict(
        lambda: {"categories": set(), "causes": set(), "attempts": set(), "nodes": set()}
    )
    for attempt_id, message in message_rows:
        meta = message_meta[str(message["message_id"])]
        meta["categories"].add(str(message["category"]))
        meta["causes"].add(str(message["cause_status"]))
        meta["attempts"].add(attempt_id)
        if message["node_id"] is not None:
            meta["nodes"].add(str(message["node_id"]))
    message_items: list[dict[str, object]] = []
    message_conflicts: list[dict[str, object]] = []
    category_counts: dict[str, int] = defaultdict(int)
    cause_counts: dict[str, int] = defaultdict(int)
    for message_id, meta in sorted(message_meta.items()):
        categories, causes = sorted(meta["categories"]), sorted(meta["causes"])
        for kind, values in (("category", categories), ("cause_status", causes)):
            if len(values) > 1:
                message_conflicts.append({"kind": kind, "message_id": message_id, "values": values})
        for value in categories:
            category_counts[value] += 1
        for value in causes:
            cause_counts[value] += 1
        message_items.append(
            {
                "message_id": message_id,
                "categories": categories,
                "cause_statuses": causes,
                "attempt_ids": sorted(meta["attempts"]),
                "node_ids": sorted(meta["nodes"]),
                "category_conflict": len(categories) > 1,
                "cause_conflict": len(causes) > 1,
            }
        )
    phase_counts: dict[tuple[str, str], int] = defaultdict(int)
    for _attempt, _node, phase, outcome in phase_events:
        phase_counts[(phase, outcome)] += 1
    coverage_complete = bool(expected) and not missing and not extra
    has_conflicts = bool(conflicts or node_conflicts or phase_conflicts or message_conflicts)
    summary_status = (
        "not_established"
        if not expected
        else "incomplete"
        if missing or extra
        else "conflicted"
        if has_conflicts
        else "complete"
    )
    return {
        "summary_status": summary_status,
        "schema_version": _SCHEMA,
        "scope": "explicit_expected_attempt_ids",
        "authority_status": "not_established",
        "input": {
            "expected_attempt_ids": expected,
            "expected_ids_sha256": _hash(expected),
            "record_count": len(records),
            "records_sha256": _hash(records),
        },
        "coverage": {
            "expected_count": len(expected),
            "observed_unique_count": len(actual),
            "missing_attempt_ids": missing,
            "unexpected_attempt_ids": extra,
            "complete": coverage_complete,
        },
        "counts": {
            "attempt_records": len(records),
            "unique_attempts": len(actual),
            "duplicate_attempt_rows": len(records) - len(actual),
            "unique_nodes": len(node_items),
            "unique_files": len(files),
            "unique_profiles": len(profiles),
            "unique_job_names": len(job_names),
            "unique_profile_jobs": len(profile_jobs),
            "unique_profile_job_repeats": len(repeats),
            "unique_messages": len(message_items),
            "message_rows": len(message_rows),
            "message_attempt_edges": len(attempt_edges),
            "message_node_edges": sum(node is not None for _, _, node in edges),
            "duplicate_message_rows": len(message_rows) - len(row_keys),
            "duplicate_message_edges": len(message_rows) - len(edges),
            "phase_rows": phase_rows,
            "unique_phase_events": unique_phase_events,
            "duplicate_phase_rows": phase_rows - unique_phase_events,
        },
        "attempt_status_counts": dict(sorted(attempt_statuses.items())),
        "unrun_reason_counts": dict(sorted(unrun_reasons.items())),
        "node_status_counts": dict(sorted(node_counts.items())),
        "phase_outcome_counts": [
            {"phase": phase, "outcome": outcome, "count": count}
            for (phase, outcome), count in sorted(phase_counts.items())
        ],
        "profiles": sorted(profiles),
        "jobs": sorted(job_names),
        "profile_jobs": [{"profile": p, "job": j} for p, j in sorted(profile_jobs)],
        "repeats": [{"profile": p, "job": j, "repeat": n} for p, j, n in sorted(repeats)],
        "files": sorted(files),
        "attempts": attempts_out,
        "nodes": node_items,
        "messages": message_items,
        "message_edges": [{"attempt_id": a, "message_id": m} for a, m in sorted(attempt_edges)],
        "node_message_edges": [
            {"attempt_id": a, "message_id": m, "node_id": n}
            for a, m, n in sorted(edges)
            if n is not None
        ],
        "message_category_counts": dict(sorted(category_counts.items())),
        "message_cause_status_counts": dict(sorted(cause_counts.items())),
        "conflicts": {
            "attempt_records": conflicts,
            "node_states": node_conflicts,
            "phase_outcomes": phase_conflicts,
            "messages": message_conflicts,
        },
        "unresolved_by_construction": [
            "Completeness is relative only to the explicit expected attempt IDs.",
            "Message categories and causes are supplied codes; no cause is inferred from text.",
            "No repository-wide, hosted-CI, or scientific authority denominator is established.",
        ],
    }
