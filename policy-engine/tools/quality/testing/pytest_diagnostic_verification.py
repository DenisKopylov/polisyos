"""Reconcile previously witnessed diagnostic receipts against an independent manifest.

The caller authenticates the manifest and replays raw reports in isolated scratch
before retaining projections. Hash agreement establishes receipt coverage only.
A compact CI receipt has invocation totals, never a unique-node denominator.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from tools.quality.testing.pytest_diagnostic_run import classify_node_phases
from tools.quality.testing.pytest_diagnostic_summary import summarize_attempts

_SHA = re.compile(r"(?:sha256:)?[0-9a-f]{64}")
_CODE = re.compile(r"[a-z][a-z0-9_.-]{0,127}")
_UNOBSERVED = frozenset(
    {"timeout", "resource_stop", "process_observation_error", "incomplete_observation"}
)


@dataclass(frozen=True)
class DiagnosticScope:
    """Source, declared inputs and measured interpreter for one attempt."""

    commit: str
    tree: str
    profile: str
    job: str
    lock_sha256: str
    inputs_sha256: str
    environment_sha256: str


@dataclass(frozen=True)
class DiagnosticReceipt:
    """A replay projection or a compact local CI command and its evidence digests."""

    scope: DiagnosticScope
    record: Mapping[str, Any]
    junit_sha256: str | None
    observer_sha256: str | None
    collection_sha256: str | None


@dataclass(frozen=True)
class ReceiptPin:
    """Expected scope and content from the caller's independent admission record."""

    scope: DiagnosticScope
    owner: str
    receipt_sha256: str


def receipt_digest(receipt: DiagnosticReceipt) -> str:
    """Bind one complete projection, ignoring only JSON object key order and whitespace."""
    raw = json.dumps(
        asdict(receipt), sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()
    return hashlib.sha256(raw).hexdigest()


def _valid_scope(scope: DiagnosticScope) -> bool:
    return (
        all(re.fullmatch("[0-9a-f]{40}", v) for v in (scope.commit, scope.tree))
        and all(_CODE.fullmatch(v) for v in (scope.profile, scope.job))
        and all(
            _SHA.fullmatch(v)
            for v in (scope.lock_sha256, scope.inputs_sha256, scope.environment_sha256)
        )
    )


class _ObservationError(ValueError):
    """A stable diagnostic code safe for the local reconciliation report."""


def _require_hash(value: object, reason: str) -> None:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise _ObservationError(reason)


def _check_compact(receipt: DiagnosticReceipt) -> None:
    """Recompute the supported collection and simple call totals without inferring nodes."""
    row = receipt.record
    if row["environment_sha256"] != receipt.scope.environment_sha256:
        raise _ObservationError("environment_mismatch")
    for key in ("binding", "receipt", "attempt", "source", "node_set", "order"):
        _require_hash(row[key + "_sha256"], "missing_binding")
    for key in ("junit_sha256", "observer_sha256", "collection_sha256"):
        if row[key] != getattr(receipt, key):
            raise _ObservationError("artifact_mismatch")
    fields = (
        "expected_count",
        "selected_count",
        "missing_count",
        "unexpected_count",
        "counted_successes",
    )
    if any(type(row[key]) is not int or row[key] < 0 for key in fields):
        raise _ObservationError("invalid_count")
    expected, selected = row["expected_count"], row["selected_count"]
    if not selected or row["unexpected_count"] or selected + row["missing_count"] != expected:
        raise _ObservationError("inconsistent_selection")
    if row["observed_status"] == "collected_only":
        status = "collected_only"
        terminal = {"unrun": selected}
        totals: dict[str, int] = {}
        exit_code = 0
    else:
        failed = row["terminal"].get("call_failed", 0)
        if type(failed) is not int or not 0 <= failed <= selected:
            raise _ObservationError("invalid_count")
        terminal = {}
        totals = {"setup/passed": selected, "teardown/passed": selected}
        if failed:
            totals["call/failed"] = terminal["call_failed"] = failed
        if selected > failed:
            totals["call/passed"] = terminal["passed"] = selected - failed
        exit_code = int(bool(failed))
        status = next(iter(terminal)) if len(terminal) == 1 else "mixed"
    scoped = status if selected == expected else "selection_incomplete"
    if (
        row["observed_status"] != status
        or row["status"] != scoped
        or row["exit"] != exit_code
        or row["counted_successes"] != (selected if scoped == "passed" else 0)
        or row["terminal"] != terminal
        or row["phase_totals"] != totals
    ):
        raise _ObservationError("inconsistent_totals")


def _check_detailed(receipt: DiagnosticReceipt) -> None:
    row = receipt.record
    scope = receipt.scope
    identity = row["source_identity"]
    if (scope.profile, scope.job, scope.environment_sha256) != (
        row["profile"],
        row["job"],
        identity["identity_sha256"],
    ):
        raise _ObservationError("scope_mismatch")
    evidence = identity["evidence_sha256"]
    if (receipt.observer_sha256, receipt.collection_sha256) != (
        evidence["phases.json"],
        evidence["collection.json"],
    ):
        raise _ObservationError("artifact_mismatch")
    status = row["status"]
    if status == "unrun":
        _require_hash(evidence["preflight.json"], "missing_preflight")
        if not row["unrun_reason"] or row["nodes"] or row["phase_reports"]:
            raise _ObservationError("invalid_preflight")
        if any((receipt.junit_sha256, receipt.collection_sha256, receipt.observer_sha256)):
            raise _ObservationError("unexpected_execution")
    elif status in _UNOBSERVED:
        if not row["unrun_reason"] or (not row["problems"] and status == "incomplete_observation"):
            raise _ObservationError("unexplained_absence")
    else:
        _require_hash(evidence["attempt.json"], "missing_attempt")
        _require_hash(evidence["process/result.json"], "missing_process")
        if row["phase_status"] != "observed" or row["problems"]:
            raise _ObservationError("incomplete_observation")
        phases: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        for event in row["phase_reports"]:
            phases[event["node_id"]].append(event)
        computed = {node: classify_node_phases(phases[node]) for node in row["nodes"]}
        if computed != row["nodes"] or not computed:
            raise _ObservationError("inconsistent_phases")
        states = set(computed.values())
        if status == "collected_only":
            if row["phase_reports"] or states != {"unrun"}:
                raise _ObservationError("invalid_collection")
        elif (
            row["unrun_reason"]
            or states & {"unrun", "incomplete"}
            or status != (next(iter(states)) if len(states) == 1 else "mixed")
        ):
            raise _ObservationError("inconsistent_terminal")
    summarize_attempts([row], expected_attempt_ids=[row["attempt_id"]])


def _problem(pin: ReceiptPin, receipt: DiagnosticReceipt) -> str | None:
    if pin.scope != receipt.scope:
        return "stale_scope"
    row = receipt.record
    if row["status"] not in _UNOBSERVED | {"unrun"}:
        _require_hash(receipt.junit_sha256, "missing_junit")
        _require_hash(receipt.observer_sha256, "missing_observer")
        _require_hash(receipt.collection_sha256, "missing_collection")
    if "schema_version" in row:
        _check_detailed(receipt)
    else:
        _check_compact(receipt)
    if receipt_digest(receipt) != pin.receipt_sha256:
        return "changed_receipt"
    return None


def verify_diagnostic_receipts(
    expected: Mapping[str, ReceiptPin], receipts: Sequence[DiagnosticReceipt]
) -> dict[str, Any]:
    """Reconcile one manifest, isolating affected attempts and preserving negative results.

    Pins come from a separately retained ledger, never from the supplied batch.
    Compact inputs cover collection, ordinary call pass/fail totals and lost
    selectors. Other outcomes require detailed records. The retry list identifies
    missing, changed or invalid observations. Genuine
    failures are routed to their owners separately. No code is executed here.
    """
    if not expected or any(
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}", key)
        or not _CODE.fullmatch(pin.owner)
        or not _valid_scope(pin.scope)
        or not re.fullmatch("[0-9a-f]{64}", pin.receipt_sha256)
        for key, pin in expected.items()
    ):
        raise ValueError("invalid expected manifest")
    grouped: dict[str, list[DiagnosticReceipt]] = defaultdict(list)
    extra = 0
    for receipt in receipts:
        key = receipt.record.get("attempt_id")
        if not isinstance(key, str) or key not in expected:
            extra += 1
            continue
        grouped[key].append(receipt)

    issues: dict[str, str] = {}
    counts: Counter[str] = Counter()
    routes: dict[str, list[str]] = defaultdict(list)
    records = []
    compact = 0
    for key, pin in sorted(expected.items()):
        if len(grouped[key]) != 1:
            issues[key] = "duplicate_receipt" if grouped[key] else "missing_receipt"
            continue
        item = grouped[key][0]
        try:
            problem = _problem(pin, item)
        except _ObservationError as exc:
            problem = str(exc)
        except (TypeError, KeyError, ValueError, AttributeError):
            problem = "invalid_observation"
        if problem:
            issues[key] = problem
            continue
        status = item.record["status"]
        counts[status] += 1
        if status not in {"passed", "collected_only"}:
            routes[pin.owner].append(key)
        if "schema_version" in item.record:
            records.append(item.record)
        else:
            compact += item.record["selected_count"]
    detailed = summarize_attempts(records, expected_attempt_ids=[r["attempt_id"] for r in records])
    return {
        "complete": not issues and not extra,
        "authority_status": "not_established",
        "expected_attempt_count": len(expected),
        "verified_attempt_count": sum(counts.values()),
        "unexpected_count": extra,
        "issues": issues,
        "retry_attempt_ids": sorted(issues),
        "attempt_status_counts": dict(sorted(counts.items())),
        "owner_routes": dict(routes),
        "detailed_counts": detailed["counts"],
        "detailed_status": detailed["summary_status"],
        "compact_selected_occurrences": compact,
    }
