"""Report responsibilities for the Fabric baseline inventory."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from tools.quality.validation.fabric_best_in_class_common import (
    FOLLOW_UP_PLACEHOLDER,
    OWNER,
    PLANES,
    STATUS_VALUES,
    _input_receipt_digest,
)


def dump_json(data: Mapping[str, Any]) -> str:
    return json.dumps(data, sort_keys=True, indent=2) + "\n"


def _md_escape(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def _md_code_text(value: object) -> str:
    """Render source text literally as Markdown code, preserving visible line breaks."""
    text = str(value)
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    rendered: list[str] = []
    for line in lines:
        longest_backtick_run = 0
        current_backtick_run = 0
        for character in line:
            if character == "`":
                current_backtick_run += 1
                longest_backtick_run = max(longest_backtick_run, current_backtick_run)
            else:
                current_backtick_run = 0
        delimiter = "`" * (longest_backtick_run + 1)
        padding = " " if line.startswith(("`", " ")) or line.endswith(("`", " ")) else ""
        rendered.append(f"{delimiter}{padding}{line}{padding}{delimiter}")
    return "<br>".join(rendered)


def _md_code_list(values: Iterable[str], *, limit: int = 5) -> str:
    rows = [f"`{value}`" for value in values]
    if not rows:
        return "-"
    if len(rows) <= limit:
        return ", ".join(rows)
    return ", ".join(rows[:limit]) + f", +{len(rows) - limit} more"


def _evidence_summary(evidence: Mapping[str, Any]) -> str:
    rows: list[str] = []
    for key, value in evidence.items():
        if isinstance(value, bool):
            rows.append(f"{_md_code_text(key)}={str(value).lower()}")
        elif isinstance(value, int):
            rows.append(f"{_md_code_text(key)}={value}")
        elif isinstance(value, str):
            rows.append(f"{_md_code_text(key)}={_md_code_text(value)}")
        elif isinstance(value, (Mapping, list)):
            rows.append(f"{_md_code_text(key)}={len(value)}")
        if len(rows) == 4:
            break
    return _md_escape("; ".join(rows) if rows else "-")


def _plane_title(plane: str) -> str:
    return {
        "source": "Source",
        "evidence": "Evidence",
        "semantics": "Semantics",
        "world": "World",
        "trust": "Trust",
    }[plane]


def render_markdown(manifest: Mapping[str, Any]) -> str:
    surfaces = [surface for surface in manifest.get("surfaces", []) if isinstance(surface, Mapping)]
    summary = manifest.get("summary", {})
    coverage = manifest.get("coverage", {})
    input_receipt = manifest.get("input_receipt", {})
    status_counts = summary.get("status_counts", {}) if isinstance(summary, Mapping) else {}
    plane_counts = summary.get("plane_counts", {}) if isinstance(summary, Mapping) else {}
    receipt = input_receipt if isinstance(input_receipt, Mapping) else {}
    receipt_inputs = receipt.get("inputs", [])
    receipt_count = len(receipt_inputs) if isinstance(receipt_inputs, list) else 0
    unresolved = receipt.get("unresolved_by_construction", [])
    unresolved_count = len(unresolved) if isinstance(unresolved, list) else 0

    lines = [
        "# Fabric Best-in-Class Inventory",
        "",
        "Freshness: 2026-04-26.",
        f"Owner: `{OWNER}`",
        "Source of truth: `tools/quality/validation/fabric_best_in_class_inventory.py`, "
        "`tools/quality/validation/fabric_best_in_class_manifest.json`, and repository "
        "source inputs listed in the manifest's `input_receipt`.",
        "Phase: 0 baseline inventory.",
        "",
        "This page is generated from "
        "`tools/quality/validation/fabric_best_in_class_manifest.json` by "
        "`tools/quality/validation/fabric_best_in_class_inventory.py`.",
        "",
        "Phase 0 is report-only: `--check` fails only when the committed manifest "
        "or report drift from the current repository inventory. It does not fail "
        "because a surface is `partial`, `missing`, `accepted_risk`, or "
        "`blocked_by_research`.",
        "",
        "## Summary",
        "",
        "| Metric | Value |",
        "| ------ | ----- |",
        f"| Schema version | `{manifest.get('schema_version')}` |",
        f"| Generated at | `{manifest.get('generated_at')}` |",
        f"| Surface count | {summary.get('surface_count', 0) if isinstance(summary, Mapping) else 0} |",
    ]
    for status in STATUS_VALUES:
        lines.append(f"| `{status}` | {status_counts.get(status, 0)} |")
    for plane in PLANES:
        lines.append(f"| `{plane}` plane surfaces | {plane_counts.get(plane, 0)} |")

    lines.extend(
        [
            "",
            "## Input Receipt",
            "",
            f"Scope: {_md_code_text(receipt.get('scope', 'not recorded'))}",
            f"Selector: {_md_code_text(receipt.get('selector', 'not recorded'))}",
            f"Explicit filesystem operations: {receipt_count}; "
            f"complete verdict: `{str(receipt.get('complete_verdict', False)).lower()}`; "
            f"unresolved boundary classes: {unresolved_count}.",
            f"Receipt SHA-256: `{_input_receipt_digest(receipt)}`.",
            "The full path, operation, status, selector, and content-hash receipt is in "
            "`tools/quality/validation/fabric_best_in_class_manifest.json` under "
            "`input_receipt`; the Markdown view binds it without duplicating its records.",
        ]
    )

    lines.extend(
        [
            "",
            "## Coverage Report",
            "",
            "| Coverage Area | Status | Evidence |",
            "| ------------- | ------ | -------- |",
        ]
    )
    if isinstance(coverage, Mapping):
        for key in (
            "source_contracts",
            "source_platform",
            "processing_guarantees",
            "source_profiles",
            "replay_fixtures",
            "quality_contracts",
            "lineage_nodes_edges",
            "temporal_support",
            "access_classification",
            "observability_governance",
            "decision_data_envelope",
            "discovery_intelligence",
            "product_api_integration",
            "public_facade_exports",
        ):
            item = coverage.get(key, {})
            if not isinstance(item, Mapping):
                continue
            lines.append(
                f"| `{key}` | `{item.get('status', 'missing')}` | {_evidence_summary(item)} |"
            )

        tests_by_plane = coverage.get("tests_by_plane", {})
        if isinstance(tests_by_plane, Mapping):
            lines.extend(
                [
                    "",
                    "## Tests By Plane",
                    "",
                    "| Plane | Tests |",
                    "| ----- | ----- |",
                ]
            )
            for plane in PLANES:
                tests = tests_by_plane.get(plane, [])
                values = [str(test) for test in tests] if isinstance(tests, list) else []
                lines.append(f"| {_plane_title(plane)} | {_md_code_list(values, limit=8)} |")

    for plane in PLANES:
        plane_surfaces = [surface for surface in surfaces if surface.get("plane") == plane]
        lines.extend(
            [
                "",
                f"## {_plane_title(plane)} Plane",
                "",
                "| ID | Status | Priority | Title | Evidence | Follow-up |",
                "| -- | ------ | -------- | ----- | -------- | --------- |",
            ]
        )
        for surface in plane_surfaces:
            follow_up = surface.get("follow_up", "")
            if surface.get("status") == "accepted_risk":
                risk = surface.get("accepted_risk", {})
                if isinstance(risk, Mapping):
                    follow_up = (
                        f"accepted risk: {_md_code_text(risk.get('reason', '-'))}; "
                        f"review {risk.get('review_date', '-')}; "
                        f"expires {risk.get('expiry_date', '-')}"
                    )
            lines.append(
                "| "
                f"`{surface.get('id')}` | "
                f"`{surface.get('status')}` | "
                f"`{surface.get('priority')}` | "
                f"{_md_escape(surface.get('title', ''))} | "
                f"{_evidence_summary(surface.get('evidence', {}))} | "
                f"{_md_escape(follow_up or '-')} |"
            )

    gap_surfaces = [
        surface
        for surface in surfaces
        if surface.get("status") in {"partial", "missing", "accepted_risk", "blocked_by_research"}
    ]
    gap_surfaces.sort(
        key=lambda surface: (
            str(surface.get("priority", "")),
            str(surface.get("status", "")),
            str(surface.get("id", "")),
        )
    )
    lines.extend(
        [
            "",
            "## Gaps By Phase And Priority",
            "",
            "| Priority | Phase | Status | ID | Owner | Follow-up / Risk |",
            "| -------- | ----- | ------ | -- | ----- | ---------------- |",
        ]
    )
    for surface in gap_surfaces:
        follow_up = surface.get("follow_up", "")
        if surface.get("status") == "accepted_risk":
            risk = surface.get("accepted_risk", {})
            if isinstance(risk, Mapping):
                follow_up = (
                    f"{_md_code_text(risk.get('reason', '-'))}; "
                    f"review {risk.get('review_date', '-')}; "
                    f"expires {risk.get('expiry_date', '-')}"
                )
        lines.append(
            "| "
            f"`{surface.get('priority')}` | "
            f"{surface.get('phase')} | "
            f"`{surface.get('status')}` | "
            f"`{surface.get('id')}` | "
            f"`{surface.get('owner')}` | "
            f"{_md_escape(follow_up or FOLLOW_UP_PLACEHOLDER)} |"
        )

    lines.extend(
        [
            "",
            "## Ratchet Mode",
            "",
            "| Stage | Behavior |",
            "| ----- | -------- |",
            "| First PR | Report-only drift check for manifest/report freshness. |",
            "| After Wave 1 hardening | P0/P1 `missing` entries fail CI unless they carry `accepted_risk`. |",
            "| After Phase 6 | Decision-bearing `untraced`, `unknown_quality`, and `non_replayable` statuses require reason codes. |",
            "",
            "## Validation",
            "",
            "```bash",
            "uv run python tools/quality/validation/fabric_wave2_strict_closure.py --check",
            "uv run python tools/quality/validation/fabric_best_in_class_inventory.py --check",
            "uv run bash tools/quality/validation/run_fabric_best_in_class_inventory.sh",
            "uv run pytest tests/repo_quality/tools/test_fabric_best_in_class_inventory.py -q",
            "```",
            "",
        ]
    )
    return "\n".join(lines)
