"""Evaluate vulnerability reports against PolicyOS release policy exceptions."""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from dataclasses import dataclass
from datetime import date
from pathlib import Path

SEVERITY_RANK = {
    "unknown": 0,
    "negligible": 0,
    "low": 1,
    "medium": 2,
    "moderate": 2,
    "high": 3,
    "critical": 4,
}


@dataclass(slots=True)
class Vulnerability:
    vuln_id: str
    severity: str
    package: str
    version: str
    fix_version: str


class _VulnerabilityReportError(ValueError):
    """Raised when a scanner report cannot establish a complete result."""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Evaluate SBOM vulnerability policy")
    parser.add_argument("--report", required=True, help="Grype JSON report path")
    parser.add_argument("--exceptions", required=True, help="TOML exception policy path")
    parser.add_argument("--fail-on-severity", default="high", help="Minimum blocking severity")
    parser.add_argument("--summary", help="Optional markdown summary output path")
    return parser.parse_args()


def load_vulnerabilities(path: Path) -> list[Vulnerability]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise _VulnerabilityReportError("report root must be a JSON object")
    if "matches" not in payload:
        raise _VulnerabilityReportError("report is missing required 'matches' array")

    matches = payload["matches"]
    if not isinstance(matches, list):
        raise _VulnerabilityReportError("report 'matches' must be an array")

    errors = payload.get("errors", [])
    if not isinstance(errors, list):
        raise _VulnerabilityReportError("report 'errors' must be an array when present")
    if errors:
        raise _VulnerabilityReportError(
            f"scanner reported {len(errors)} error(s); results are incomplete"
        )

    vulns: list[Vulnerability] = []
    for index, match in enumerate(matches):
        if not isinstance(match, dict):
            raise _VulnerabilityReportError(f"report match {index} must be an object")

        vuln = match.get("vulnerability")
        if not isinstance(vuln, dict):
            raise _VulnerabilityReportError(
                f"report match {index} is missing a vulnerability object"
            )
        artifact = match.get("artifact")
        if not isinstance(artifact, dict):
            raise _VulnerabilityReportError(f"report match {index} is missing an artifact object")

        vuln_id = vuln.get("id")
        if not isinstance(vuln_id, str) or not vuln_id.strip():
            raise _VulnerabilityReportError(
                f"report match {index} vulnerability id must be a non-empty string"
            )
        # Grype permits an omitted severity. Preserve the established policy that
        # missing/unknown severity maps to rank zero; reject only malformed types.
        severity = vuln.get("severity", "unknown")
        if not isinstance(severity, str):
            raise _VulnerabilityReportError(
                f"report match {index} vulnerability severity must be a string"
            )

        package = artifact.get("name")
        if not isinstance(package, str) or not package.strip():
            raise _VulnerabilityReportError(
                f"report match {index} artifact name must be a non-empty string"
            )
        version = artifact.get("version", "")
        if not isinstance(version, str):
            raise _VulnerabilityReportError(
                f"report match {index} artifact version must be a string"
            )

        # Grype attaches fix metadata to the vulnerability record, not the match.
        raw_fix = vuln.get("fix")
        if raw_fix is not None and not isinstance(raw_fix, dict):
            raise _VulnerabilityReportError(
                f"report match {index} vulnerability fix must be an object"
            )
        fix = raw_fix or {}
        fix_versions = fix.get("versions", [])
        if fix_versions is None:
            fix_versions = []
        elif not isinstance(fix_versions, list) or any(
            not isinstance(fix_version, str) for fix_version in fix_versions
        ):
            raise _VulnerabilityReportError(
                f"report match {index} vulnerability fix versions must be an array "
                "of strings or null"
            )
        vulns.append(
            Vulnerability(
                vuln_id=vuln_id,
                severity=severity.lower(),
                package=package,
                version=version,
                fix_version=fix_versions[0] if fix_versions else "",
            )
        )
    return vulns


def load_exceptions(path: Path) -> list[dict[str, str]]:
    payload = tomllib.loads(path.read_text(encoding="utf-8"))
    return list(payload.get("exception", []))


def evaluate(
    vulns: list[Vulnerability], exceptions: list[dict[str, str]], threshold: str
) -> tuple[list[Vulnerability], list[str]]:
    threshold_rank = SEVERITY_RANK[threshold.lower()]
    today = date.today()
    blockers: list[Vulnerability] = []
    notes: list[str] = []

    for vuln in vulns:
        if SEVERITY_RANK.get(vuln.severity, 0) < threshold_rank:
            continue

        matched_exception = None
        for exception in exceptions:
            package = exception.get("package", "").strip()
            if exception.get("id") != vuln.vuln_id:
                continue
            if package and package != vuln.package:
                continue
            matched_exception = exception
            break

        if matched_exception is None:
            blockers.append(vuln)
            continue

        expiry = matched_exception.get("expires_on")
        if not expiry:
            blockers.append(vuln)
            notes.append(f"{vuln.vuln_id} has an exception without expires_on")
            continue

        if date.fromisoformat(expiry) < today:
            blockers.append(vuln)
            notes.append(f"{vuln.vuln_id} exception expired on {expiry}")
            continue

        reason = matched_exception.get("reason", "no reason recorded")
        notes.append(f"{vuln.vuln_id} tolerated until {expiry}: {reason}")

    return blockers, notes


def write_summary(
    path: Path,
    vulnerabilities: list[Vulnerability],
    blockers: list[Vulnerability],
    notes: list[str],
) -> None:
    lines = ["# Vulnerability Policy Summary", ""]
    lines.append(f"- Reported matches: {len(vulnerabilities)}")
    lines.append(f"- Blocking matches: {len(blockers)}")
    lines.append("")

    if blockers:
        lines.extend(
            [
                "## Blocking Findings",
                "",
                "| ID | Severity | Package | Version | Fix |",
                "|---|---|---|---|---|",
            ]
        )
        for vuln in blockers:
            lines.append(
                f"| `{vuln.vuln_id}` | {vuln.severity} | `{vuln.package}` | `{vuln.version}` | `{vuln.fix_version or 'n/a'}` |"
            )
        lines.append("")

    if notes:
        lines.extend(["## Notes", ""])
        lines.extend(f"- {note}" for note in notes)
        lines.append("")

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    args = parse_args()
    try:
        vulnerabilities = load_vulnerabilities(Path(args.report))
    except _VulnerabilityReportError as exc:
        print(f"Invalid vulnerability report: {exc}", file=sys.stderr)
        return 2
    exceptions = load_exceptions(Path(args.exceptions))
    blockers, notes = evaluate(vulnerabilities, exceptions, args.fail_on_severity)

    if args.summary:
        write_summary(Path(args.summary), vulnerabilities, blockers, notes)

    if blockers:
        for vuln in blockers:
            print(
                f"Blocking vulnerability: {vuln.vuln_id} {vuln.severity} "
                f"{vuln.package}@{vuln.version}"
            )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
