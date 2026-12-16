#!/usr/bin/env python3
"""Run the Phase D6 path-aware documentation drift gate.

This checker turns the D6 documentation rules into one callable gate:

* detect which docs-sensitive surfaces changed relative to git;
* require the matching evidence/docs updates for those surfaces;
* dispatch the existing canonical generators and validators only when needed.
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from tools.lib.imports import repo_root_from
from tools.quality.validation import docs_review_git, docs_semantic_contracts

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

REPO_ROOT = repo_root_from(__file__)
IMPACT_NOTE = "docs/reference/documentation-inventory.md"

TOOLS_REFERENCE_PATTERNS = ("tools/**",)
DOCS_LIFECYCLE_PATTERNS = (
    "docs/adr/**",
    "docs/plans/**",
    "docs/archive/**",
    "architecture/tooling/mkdocs/**",
    "mkdocs.yml",
)
EXTENSION_EXAMPLE_PATTERNS = (
    "architecture/extension_points.toml",
    "examples/extensions/**",
)
DOCS_OR_README_PATTERNS = (
    "docs/**",
    "mkdocs.yml",
    "README.md",
    "apps/**/README.md",
    "packages/*/README.md",
    "src/polisyos/**/README.md",
    "tools/**/README.md",
)
PUBLICATION_CONFIG_PATTERNS = ("architecture/tooling/mkdocs/**", "mkdocs.yml")
FACADE_PATTERNS = (
    "src/polisyos/**/__init__.py",
    "architecture/public_surface/contract.toml",
    "architecture/generated_artifacts.toml",
)
IR_OR_SCHEMA_PATTERNS = (
    "src/polisyos/ir/**",
    "schemas/**",
)
RUNTIME_HTTP_PATTERNS = ("src/polisyos/runtime/http/**",)
RUNTIME_OPENAPI_SNAPSHOT_PATTERNS = ("schemas/runtime_api_v1.openapi.json",)
POLICY_CONTRACT_SOURCE_PATTERNS = (
    "tools/quality/validation/docs_semantic_contracts.py",
    *(path.as_posix() for path in docs_semantic_contracts.SOURCE_PATHS),
)
SEMANTIC_DOCSTRING_PATTERNS = (
    "src/polisyos/**/__init__.py",
    "src/polisyos/runtime/http/*.py",
    "src/polisyos/runtime/http/**/*.py",
)
FRONTEND_API_PATTERNS = (
    "packages/runtime-api-client/**",
    "apps/runtime-dashboard/src/api/**",
    "apps/runtime-dashboard/src/test/contracts/**",
    "apps/runtime-reference-shell/**",
)
RUNTIME_EVIDENCE_PATTERNS = (
    "schemas/runtime_api_v1.openapi.json",
    "docs/reference/api/**",
    "docs/how-to/deploy-runtime.md",
    "docs/how-to/use-control-plane.md",
    "docs/runbooks/runtime-api-outage.md",
    "packages/runtime-api-client/README.md",
    "apps/runtime-dashboard/README.md",
    IMPACT_NOTE,
)
FABRIC_CONNECTOR_PATTERNS = ("src/polisyos/fabric/connectors/**",)
FABRIC_EVIDENCE_PATTERNS = (
    "docs/reference/fabric/**",
    "docs/connectors/CONTRIBUTING.md",
    "docs/how-to/add-data-source.md",
    "docs/how-to/manage-generated-artifacts.md",
    IMPACT_NOTE,
)
SCIENTIST_EVIDENCE_PATTERNS = (
    "docs/reference/scientist/**",
    IMPACT_NOTE,
)
FOUNDRY_EVIDENCE_PATTERNS = (
    "docs/reference/foundry/**",
    "docs/benchmarks/**",
    "docs/explanation/causal-engine.md",
    IMPACT_NOTE,
)
FRONTEND_EVIDENCE_PATTERNS = (
    "packages/runtime-api-client/README.md",
    "apps/runtime-dashboard/README.md",
    "apps/runtime-reference-shell/README.md",
    "docs/how-to/onboarding/frontend-engineer.md",
    "docs/runbooks/broken-contract-generation.md",
    "docs/reference/generated-artifacts.md",
    IMPACT_NOTE,
)
SECURITY_DOC_PATTERNS = (
    "docs/reference/security-compliance.md",
    "docs/explanation/security-model.md",
    IMPACT_NOTE,
)
SECURITY_RUNBOOK_PATTERNS = (
    "docs/runbooks/**",
    "docs/reference/operations/platform-acceptance-audit.md",
    "docs/archive/reports/platform-acceptance.manual.toml",
    IMPACT_NOTE,
)
SECURITY_PATH_TOKEN_PATTERN = re.compile(
    r"(?<![a-z0-9])(?:auth|tenant|audit|sign|csrf|jwt|compliance)"
)


@dataclass(frozen=True)
class GateCommand:
    """Describe one canonical command dispatched by the docs gate."""

    key: str
    label: str
    argv: tuple[str, ...]


@dataclass(frozen=True)
class GateFinding:
    """Describe one missing-evidence or missing-docs finding."""

    rule_id: str
    message: str


@dataclass(frozen=True)
class GatePlan:
    """Bundle the commands and findings required for one change set."""

    commands: tuple[GateCommand, ...]
    findings: tuple[GateFinding, ...]


GATE_COMMANDS: dict[str, GateCommand] = {
    "tools_reference": GateCommand(
        key="tools_reference",
        label="verify generated tools reference",
        argv=(
            "uv",
            "run",
            "polisyos-tools",
            "docs",
            "--check",
            "--output",
            "docs/reference/tools.md",
        ),
    ),
    "docs_lifecycle": GateCommand(
        key="docs_lifecycle",
        label="verify docs lifecycle, ADR index, nav, and README/AUTHORING coverage",
        argv=(
            "uv",
            "run",
            "polisyos-tools",
            "validation",
            "check-docs-lifecycle",
            "--reference-scope",
            "live-authored",
        ),
    ),
    "extension_examples": GateCommand(
        key="extension_examples",
        label="verify installable extension examples and entry-point discovery",
        argv=("uv", "run", "polisyos-tools", "validation", "check-extension-examples"),
    ),
    "tool_configs": GateCommand(
        key="tool_configs",
        label="verify generated MkDocs/Ruff/mypy config drift",
        argv=("uv", "run", "polisyos-tools", "workspace", "tool-configs", "--check"),
    ),
    "public_surface": GateCommand(
        key="public_surface",
        label="verify public-surface and README freshness guardrails",
        argv=("uv", "run", "polisyos-tools", "architecture", "guardrails", "check"),
    ),
    "schema_docs": GateCommand(
        key="schema_docs",
        label="verify schema snapshots and IR reference docs",
        argv=(
            "uv",
            "run",
            "--extra",
            "ml",
            "python",
            "tools/quality/diagnostics/gen_schema.py",
            "--check",
        ),
    ),
    "runtime_api": GateCommand(
        key="runtime_api",
        label="verify Runtime API OpenAPI and generated client drift",
        argv=(
            "uv",
            "run",
            "--extra",
            "runtime",
            "--extra",
            "ml",
            "python",
            "tools/ops_runners/runtime/check_runtime_api_contract.py",
        ),
    ),
    "docs_accuracy": GateCommand(
        key="docs_accuracy",
        label="verify docs freshness baseline",
        argv=("uv", "run", "polisyos-tools", "validation", "check-docs-freshness-baseline"),
    ),
    "semantic_docstrings": GateCommand(
        key="semantic_docstrings",
        label="verify semantic public-surface docstrings",
        argv=(),
    ),
    "strict_docs_build": GateCommand(
        key="strict_docs_build",
        label="build documentation site in strict mode",
        argv=("uv", "run", "--extra", "docs", "python", "-m", "mkdocs", "build", "--strict"),
    ),
}


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the path-aware Phase D6 documentation drift gate."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root containing docs/, src/, tools/, and mkdocs.yml.",
    )
    parser.add_argument(
        "--base-ref",
        default=None,
        help=(
            "Git ref/SHA used to compute the change set. "
            "When omitted, compare the current worktree against HEAD."
        ),
    )
    parser.add_argument(
        "--head-ref",
        default="HEAD",
        help="Git ref/SHA to diff against the resolved base. Defaults to HEAD.",
    )
    parser.add_argument(
        "--changed-path",
        action="append",
        default=[],
        help=(
            "Explicit repo-relative changed path override. Repeat to bypass git diff "
            "and evaluate only the listed paths."
        ),
    )
    return parser.parse_args(argv)


def _run_git(repo_root: Path, args: Sequence[str]) -> str:
    completed = subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _try_git(repo_root: Path, args: Sequence[str]) -> str | None:
    try:
        return _run_git(repo_root, args)
    except subprocess.CalledProcessError:
        return None


def _git_environment() -> dict[str, str]:
    return {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1"}


def _load_git_window(
    repo_root: Path, *, base_ref: str | None, head_ref: str
) -> docs_review_git.GitWindow:
    if base_ref in ("0" * 40, "0" * 64):
        raise docs_review_git.ReviewError(
            "An all-zero before-SHA identifies a new ref without a comparison base. "
            "Supply an existing base or an explicit --changed-path selection."
        )
    if base_ref is None and head_ref != "HEAD":
        raise docs_review_git.ReviewError("An explicit --head-ref requires --base-ref.")

    git_bytes = partial(docs_review_git._git_bytes, environment=_git_environment())
    return docs_review_git._resolve_git_window(
        repo_root,
        base_ref=base_ref,
        head_ref=head_ref if base_ref is not None else None,
        dependencies=docs_review_git.GitReviewDependencies(
            resolve_commit=partial(docs_review_git._resolve_commit, git_bytes=git_bytes),
            select_changed_paths=partial(
                docs_review_git._select_changed_paths,
                git_bytes=git_bytes,
                nul_paths=docs_review_git._nul_paths,
            ),
            porcelain_status=partial(
                docs_review_git._porcelain_status, git_environment=_git_environment
            ),
            git_environment=_git_environment,
            error_type=docs_review_git.ReviewError,
        ),
    )


def _head_readme_paths(repo_root: Path, head_commit: str) -> frozenset[str]:
    raw = docs_review_git._git_bytes(
        repo_root,
        "ls-tree",
        "-r",
        "-z",
        head_commit,
        "--",
        "src/polisyos",
        IMPACT_NOTE,
        environment=_git_environment(),
    )
    paths = set()
    for entry in docs_review_git._nul_paths(raw, command="ls-tree"):
        metadata, _, raw_path = entry.partition(b"\t")
        if metadata.startswith((b"100644 blob ", b"100755 blob ")):
            path = os.fsdecode(raw_path)
            if path.endswith("/README.md") or path == IMPACT_NOTE:
                paths.add(path)
    return frozenset(paths)


def _repo_prefix_from_git_root(repo_root: Path) -> str:
    git_root = _try_git(repo_root, ("rev-parse", "--show-toplevel"))
    if not git_root:
        return ""
    try:
        return repo_root.resolve().relative_to(Path(git_root).resolve()).as_posix()
    except ValueError:
        return ""


def normalize_changed_paths(repo_root: Path, paths: Iterable[str]) -> tuple[str, ...]:
    """Normalize git paths to be relative to ``repo_root``.

    ``policy-engine`` lives inside a larger git checkout, so tracked files can
    arrive as ``policy-engine/src/...`` while untracked files arrive as
    ``src/...``. D6 rules operate on product-root-relative paths.
    """

    prefix = _repo_prefix_from_git_root(repo_root)
    normalized: set[str] = set()
    for raw_path in paths:
        path = raw_path.strip().replace("\\", "/")
        if not path:
            continue
        if prefix and path == prefix:
            continue
        if prefix and path.startswith(f"{prefix}/"):
            path = path[len(prefix) + 1 :]
        normalized.add(path)
    return tuple(sorted(normalized))


def load_changed_paths(repo_root: Path, *, base_ref: str | None, head_ref: str) -> tuple[str, ...]:
    """Return product-relative paths from an established Git comparison.

    Raises:
        docs_review_git.ReviewError: If Git cannot establish the requested change window.
    """
    return _load_git_window(repo_root, base_ref=base_ref, head_ref=head_ref).paths


def _matches(path: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatch(path, pattern) for pattern in patterns)


def _has_changed(paths: Sequence[str], patterns: Iterable[str]) -> bool:
    return any(_matches(path, patterns) for path in paths)


def _has_keyword_match(paths: Sequence[str], *, prefix: str, keywords: Iterable[str]) -> bool:
    return any(
        path.startswith(prefix) and any(keyword in path for keyword in keywords) for path in paths
    )


def _matching_paths(paths: Sequence[str], patterns: Iterable[str]) -> tuple[str, ...]:
    return tuple(path for path in paths if _matches(path, patterns))


def _format_paths(paths: Sequence[str]) -> str:
    if not paths:
        return "(none)"
    if len(paths) <= 4:
        return ", ".join(f"`{path}`" for path in paths)
    head = ", ".join(f"`{path}`" for path in paths[:4])
    return f"{head}, and {len(paths) - 4} more"


def _format_patterns(patterns: Sequence[str]) -> str:
    return ", ".join(f"`{pattern}`" for pattern in patterns)


def _facade_readmes(
    paths: Sequence[str], *, readme_exists: Callable[[str], bool]
) -> tuple[str, ...]:
    readmes: set[str] = set()
    source_root = Path("src/polisyos")
    for path in paths:
        candidate = Path(path)
        if candidate.name != "__init__.py" or not candidate.is_relative_to(source_root):
            continue
        readme = candidate.with_name("README.md")
        for parent in candidate.parents:
            if not parent.is_relative_to(source_root):
                break
            parent_readme = parent / "README.md"
            if readme_exists(parent_readme.as_posix()):
                readme = parent_readme
                break
        readmes.add(readme.as_posix())
    return tuple(sorted(readmes))


def _module_prefixes(paths: Sequence[str]) -> tuple[str, ...]:
    prefixes: set[str] = set()
    for path in paths:
        candidate = Path(path)
        if candidate.suffix != ".py":
            continue
        if candidate.parts[:2] != ("src", "polisyos"):
            continue
        parts = list(candidate.parts[1:])
        if parts[-1] == "__init__.py":
            module_parts = parts[:-1]
        else:
            parts[-1] = parts[-1].removesuffix(".py")
            module_parts = parts
        prefixes.add(".".join(module_parts))
    return tuple(sorted(prefixes))


def _build_semantic_docstrings_command(changed_paths: Sequence[str]) -> GateCommand:
    prefixes = _module_prefixes(changed_paths)
    argv = [
        "uv",
        "run",
        "polisyos-tools",
        "validation",
        "check-docstring-quality",
        "--repo-root",
        ".",
        "--allowlist",
        "tools/quality/validation/docstring_quality_allowlist.txt",
        "--coverage-scope",
        "public-surface",
        "--minimum-coverage",
        "85",
    ]
    for prefix in prefixes:
        argv.extend(["--module-prefix", prefix])
    return GateCommand(
        key="semantic_docstrings",
        label="verify semantic public-surface docstrings for changed modules",
        argv=tuple(argv),
    )


def _is_scientist_docs_sensitive(path: str) -> bool:
    if not path.startswith("src/polisyos/scientist/"):
        return False
    return any(keyword in path for keyword in ("workflow", "govern", "causal"))


def _is_foundry_docs_sensitive(path: str) -> bool:
    if not path.startswith("src/polisyos/foundry/"):
        return False
    return any(keyword in path for keyword in ("compile", "execute", "methods", "calibration"))


def _is_security_sensitive(path: str) -> bool:
    normalized = path.casefold()
    if normalized.startswith("src/polisyos/core/security/"):
        return True
    if normalized.startswith("src/polisyos/runtime/http/"):
        return SECURITY_PATH_TOKEN_PATTERN.search(normalized) is not None
    if not normalized.startswith(("src/polisyos/", "tools/")):
        return False
    return SECURITY_PATH_TOKEN_PATTERN.search(normalized) is not None


def build_gate_plan(
    changed_paths: Sequence[str],
    *,
    repo_root: Path = REPO_ROOT,
    head_readme_paths: frozenset[str] | None = None,
) -> GatePlan:
    """Build the D6 plan using README evidence from the selected tree or worktree."""

    command_keys: list[str] = []
    dynamic_commands: dict[str, GateCommand] = {}
    findings: list[GateFinding] = []
    semantic_docstring_paths = _matching_paths(changed_paths, SEMANTIC_DOCSTRING_PATTERNS)

    def add_command(key: str) -> None:
        if key not in command_keys:
            if key == "semantic_docstrings":
                dynamic_commands[key] = _build_semantic_docstrings_command(semantic_docstring_paths)
            command_keys.append(key)

    def readme_exists(path: str) -> bool:
        if head_readme_paths is not None:
            return path in head_readme_paths
        return (repo_root / path).is_file()

    if _has_changed(changed_paths, TOOLS_REFERENCE_PATTERNS):
        add_command("tools_reference")
    if _has_changed(changed_paths, DOCS_LIFECYCLE_PATTERNS):
        add_command("docs_lifecycle")
    if _has_changed(changed_paths, EXTENSION_EXAMPLE_PATTERNS):
        add_command("docs_lifecycle")
        add_command("extension_examples")
    if _has_changed(
        changed_paths, ("architecture/tooling/**", "mkdocs.yml", "mypy.ini", "ruff.toml")
    ):
        add_command("tool_configs")

    docs_or_readme_changed = _has_changed(changed_paths, DOCS_OR_README_PATTERNS)
    facade_changed = _has_changed(changed_paths, FACADE_PATTERNS)
    runtime_http_changed = _has_changed(changed_paths, RUNTIME_HTTP_PATTERNS)
    runtime_openapi_snapshot_changed = _has_changed(
        changed_paths, RUNTIME_OPENAPI_SNAPSHOT_PATTERNS
    )
    policy_contract_source_changed = _has_changed(changed_paths, POLICY_CONTRACT_SOURCE_PATTERNS)
    ir_or_schema_changed = _has_changed(changed_paths, IR_OR_SCHEMA_PATTERNS)
    frontend_api_changed = _has_changed(changed_paths, FRONTEND_API_PATTERNS)
    fabric_connector_changed = _has_changed(changed_paths, FABRIC_CONNECTOR_PATTERNS)
    scientist_changed = any(_is_scientist_docs_sensitive(path) for path in changed_paths)
    foundry_changed = any(_is_foundry_docs_sensitive(path) for path in changed_paths)
    security_changed = any(_is_security_sensitive(path) for path in changed_paths)

    if facade_changed:
        add_command("public_surface")
    if ir_or_schema_changed:
        add_command("schema_docs")
    if runtime_http_changed or frontend_api_changed or runtime_openapi_snapshot_changed:
        add_command("runtime_api")
    publication_config_changed = _has_changed(changed_paths, PUBLICATION_CONFIG_PATTERNS)
    if docs_or_readme_changed or publication_config_changed or policy_contract_source_changed:
        add_command("docs_accuracy")
        add_command("strict_docs_build")
    if semantic_docstring_paths and (facade_changed or runtime_http_changed):
        add_command("semantic_docstrings")

    if runtime_http_changed and not _has_changed(changed_paths, RUNTIME_EVIDENCE_PATTERNS):
        touched = _format_paths(_matching_paths(changed_paths, RUNTIME_HTTP_PATTERNS))
        findings.append(
            GateFinding(
                rule_id="runtime_api_evidence",
                message=(
                    "Runtime HTTP changes require Runtime API docs or OpenAPI evidence updates. "
                    f"Touched: {touched}. "
                    f"Expected one of: {_format_patterns(RUNTIME_EVIDENCE_PATTERNS)}."
                ),
            )
        )

    if fabric_connector_changed and not _has_changed(changed_paths, FABRIC_EVIDENCE_PATTERNS):
        touched = _format_paths(_matching_paths(changed_paths, FABRIC_CONNECTOR_PATTERNS))
        findings.append(
            GateFinding(
                rule_id="fabric_connector_docs",
                message=(
                    "Fabric connector changes require connector docs or an impact note. "
                    f"Touched: {touched}. "
                    f"Expected one of: {_format_patterns(FABRIC_EVIDENCE_PATTERNS)}."
                ),
            )
        )

    if scientist_changed and not _has_changed(changed_paths, SCIENTIST_EVIDENCE_PATTERNS):
        touched = tuple(path for path in changed_paths if _is_scientist_docs_sensitive(path))
        findings.append(
            GateFinding(
                rule_id="scientist_docs",
                message=(
                    "Scientist workflow/governance/causal changes require Scientist reference "
                    f"docs or an impact note. Touched: {_format_paths(touched)}. "
                    f"Expected one of: {_format_patterns(SCIENTIST_EVIDENCE_PATTERNS)}."
                ),
            )
        )

    if foundry_changed and not _has_changed(changed_paths, FOUNDRY_EVIDENCE_PATTERNS):
        touched = tuple(path for path in changed_paths if _is_foundry_docs_sensitive(path))
        findings.append(
            GateFinding(
                rule_id="foundry_docs",
                message=(
                    "Foundry compile/execute/method/calibration changes require Foundry reference, "
                    f"benchmark docs, or an impact note. Touched: {_format_paths(touched)}. "
                    f"Expected one of: {_format_patterns(FOUNDRY_EVIDENCE_PATTERNS)}."
                ),
            )
        )

    if frontend_api_changed and not _has_changed(changed_paths, FRONTEND_EVIDENCE_PATTERNS):
        touched = _format_paths(_matching_paths(changed_paths, FRONTEND_API_PATTERNS))
        findings.append(
            GateFinding(
                rule_id="frontend_docs",
                message=(
                    "Frontend API client/dashboard API changes require frontend docs coverage "
                    f"or an impact note. Touched: {touched}. "
                    f"Expected one of: {_format_patterns(FRONTEND_EVIDENCE_PATTERNS)}."
                ),
            )
        )

    if security_changed:
        touched = tuple(path for path in changed_paths if _is_security_sensitive(path))
        if not _has_changed(changed_paths, SECURITY_DOC_PATTERNS):
            findings.append(
                GateFinding(
                    rule_id="security_docs",
                    message=(
                        "Security/auth/tenant/signing/audit/compliance changes require "
                        "security/compliance docs coverage. "
                        f"Touched: {_format_paths(touched)}. "
                        f"Expected one of: {_format_patterns(SECURITY_DOC_PATTERNS)}."
                    ),
                )
            )
        if not _has_changed(changed_paths, SECURITY_RUNBOOK_PATTERNS):
            findings.append(
                GateFinding(
                    rule_id="security_runbooks",
                    message=(
                        "Security/auth/tenant/signing/audit/compliance changes require runbook "
                        "or rehearsal-ledger evidence. "
                        f"Touched: {_format_paths(touched)}. "
                        f"Expected one of: {_format_patterns(SECURITY_RUNBOOK_PATTERNS)}."
                    ),
                )
            )

    impact_note_changed = IMPACT_NOTE in changed_paths and readme_exists(IMPACT_NOTE)
    if facade_changed and not impact_note_changed:
        missing_readmes = tuple(
            path
            for path in _facade_readmes(changed_paths, readme_exists=readme_exists)
            if path not in changed_paths or not readme_exists(path)
        )
        if missing_readmes:
            findings.append(
                GateFinding(
                    rule_id="readme_freshness",
                    message=(
                        "Each changed public package facade needs its matching package README "
                        f"updated or an impact note in `{IMPACT_NOTE}`. "
                        f"Missing: {_format_patterns(missing_readmes)}."
                    ),
                )
            )

    return GatePlan(
        commands=tuple(dynamic_commands.get(key, GATE_COMMANDS[key]) for key in command_keys),
        findings=tuple(findings),
    )


def _run_gate_commands(repo_root: Path, commands: Sequence[GateCommand]) -> list[str]:
    errors: list[str] = []
    for command in commands:
        printable = shlex.join(command.argv)
        print(f"[docs-gate] {command.label}")
        print(f"[docs-gate] $ {printable}")
        completed = subprocess.run(command.argv, cwd=repo_root, check=False)  # noqa: S603
        if completed.returncode != 0:
            errors.append(
                f"{command.label} failed with exit code {completed.returncode}: {printable}"
            )
            break
    return errors


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    repo_root = args.repo_root.resolve()
    print(f"Docs drift gate for {repo_root}")
    head_readme_paths = None
    if args.changed_path:
        changed_paths = normalize_changed_paths(repo_root, args.changed_path)
        print("- selector: explicit --changed-path entries")
    else:
        try:
            window = _load_git_window(repo_root, base_ref=args.base_ref, head_ref=args.head_ref)
            if window.head_commit and _has_changed(window.paths, FACADE_PATTERNS):
                head_readme_paths = _head_readme_paths(repo_root, window.head_commit)
        except (docs_review_git.ReviewError, UnicodeError) as exc:
            print("Docs drift gate UNRUN")
            print(f"- requested Git base {args.base_ref!r} and head {args.head_ref!r}")
            print(f"- [git_diff_unavailable] {exc}")
            return 1
        changed_paths = window.paths
        print(f"- selector: {window.selection}")
        if window.comparison_base is None:
            print(f"- comparison: worktree against {window.checkout_commit}")
        else:
            print(f"- comparison: {window.comparison_base}..{window.head_commit}")
            if head_readme_paths is not None:
                print(f"- README evidence: {len(head_readme_paths)} files in the selected head")
    plan = build_gate_plan(changed_paths, repo_root=repo_root, head_readme_paths=head_readme_paths)

    print(f"- changed files: {len(changed_paths)}")
    if changed_paths:
        print(f"- change window: {_format_paths(changed_paths)}")

    if not plan.commands and not plan.findings:
        print("- no docs-sensitive D6 rules were triggered")
        return 0

    errors = _run_gate_commands(repo_root, plan.commands)
    all_findings = list(plan.findings)
    all_findings.extend(GateFinding(rule_id="command_failure", message=error) for error in errors)

    if all_findings:
        print("Docs drift gate FAILED:")
        for finding in all_findings:
            print(f"- [{finding.rule_id}] {finding.message}")
        return 1

    print("Docs drift gate passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
