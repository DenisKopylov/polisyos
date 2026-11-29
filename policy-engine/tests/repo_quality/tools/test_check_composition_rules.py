"""Regression coverage for production-only dashboard composition scans."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


def _write_source(root: Path, relative_path: str, source: str) -> None:
    target = root / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")


def test_composition_scan_flags_production_and_ignores_test_and_fixture_sources(
    tmp_path: Path,
) -> None:
    product_root = tmp_path / "policy-engine"
    surface = "apps/runtime-dashboard/src/shared/ui/quantity"

    _write_source(
        product_root,
        f"{surface}/ProvenanceCard.tsx",
        "<ProvenancePopover><TrustMetadata /></ProvenancePopover>",
    )
    _write_source(
        product_root,
        f"{surface}/ProvenancePopover.test.tsx",
        "<ProvenancePopover><TrustMetadata /></ProvenancePopover>",
    )
    _write_source(
        product_root,
        f"{surface}/fixtures/StackingExample.tsx",
        "<ProvenancePopover><TrustMetadata /></ProvenancePopover>",
    )
    _write_source(product_root, f"{surface}/Quantity.tsx", "<Quantity />")

    runner = """
import { findForbiddenCompositionViolations } from "./tools/design/check-composition-rules.ts";
const root = process.argv.at(-1);
const failures = findForbiddenCompositionViolations(root, [
  "apps/runtime-dashboard/src/shared/ui/quantity",
]);
let missingSurfaceFailedClosed = false;
try {
  findForbiddenCompositionViolations(root, ["missing-production-surface"]);
} catch {
  missingSurfaceFailedClosed = true;
}
process.stdout.write(JSON.stringify({ failures, missingSurfaceFailedClosed }));
"""
    result = subprocess.run(
        [
            "node",
            "--experimental-strip-types",
            "--input-type=module",
            "-e",
            runner,
            str(product_root),
        ],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "failures": [
            f"{surface}/ProvenanceCard.tsx stacks provenance and trust without inspector collapse."
        ],
        "missingSurfaceFailedClosed": True,
    }
