from __future__ import annotations

import json
import subprocess
from html import unescape
from pathlib import Path

import pytest

from tools.cli import main as cli_main
from tools.quality.validation import check_docs_accuracy, check_docs_gate, docs_semantic_contracts
from tools.quality.validation.check_docs_gate import build_gate_plan, normalize_changed_paths
from tools.quality.validation.check_docstring_quality import (
    DocstringSubject,
    TargetRef,
    filter_subjects_by_prefix,
    inspect_public_subjects,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


def _command_keys(plan) -> set[str]:
    return {command.key for command in plan.commands}


def _finding_ids(plan) -> set[str]:
    return {finding.rule_id for finding in plan.findings}


@pytest.mark.parametrize(
    "path",
    [
        "architecture/tooling/mkdocs/nav/30-reference.yml",
        "architecture/tooling/mkdocs/base.yml",
        "architecture/tooling/mkdocs/validation.yml",
        "architecture/tooling/mkdocs/exclude_docs.yml",
        "architecture/tooling/mkdocs/generated.yml",
        "mkdocs.yml",
    ],
)
def test_publication_config_changes_run_accuracy_and_strict_build(path: str) -> None:
    plan = build_gate_plan((path,))

    assert tuple(command.key for command in plan.commands) == (
        "docs_lifecycle",
        "tool_configs",
        "docs_accuracy",
        "strict_docs_build",
    )
    assert plan.findings == ()


@pytest.mark.parametrize(
    "path",
    [
        "architecture/tooling/ruff/workspace_root.toml",
        "architecture/tooling/mypy/workspace_root.ini",
        "architecture/tooling/tool_config_split.toml",
    ],
)
def test_unrelated_tooling_config_changes_keep_their_existing_gate_plan(path: str) -> None:
    plan = build_gate_plan((path,))

    assert tuple(command.key for command in plan.commands) == ("tool_configs",)
    assert plan.findings == ()


def test_runtime_http_changes_require_runtime_api_evidence() -> None:
    plan = build_gate_plan(("src/polisyos/runtime/http/app.py",))

    assert "runtime_api" in _command_keys(plan)
    assert "runtime_api_evidence" in _finding_ids(plan)
    runtime_command = next(command for command in plan.commands if command.key == "runtime_api")
    assert "--skip-client-drift" not in runtime_command.argv


def test_changed_paths_normalize_nested_product_root(tmp_path: Path) -> None:
    outer = tmp_path / "checkout"
    repo_root = outer / "policy-engine"
    repo_root.mkdir(parents=True)
    subprocess.run(
        ["git", "init"],  # noqa: S607
        cwd=outer,
        check=True,
        capture_output=True,
        text=True,
    )

    normalized = normalize_changed_paths(
        repo_root,
        (
            "policy-engine/src/polisyos/runtime/http/app.py",
            "docs/reference/api/index.md",
        ),
    )

    assert normalized == (
        "docs/reference/api/index.md",
        "src/polisyos/runtime/http/app.py",
    )


def _git_checkout(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        [
            "git",
            "-c",
            "user.name=Docs Gate",
            "-c",
            "user.email=docs@example.test",
            "-c",
            "commit.gpgSign=false",
            *args,
        ],  # noqa: S607
        cwd=repo,
        text=True,
    ).strip()


@pytest.fixture
def docs_gate_change_window(tmp_path: Path) -> tuple[Path, str]:
    repo_root = tmp_path / "policy-engine"
    repo_root.mkdir()
    _git_checkout(tmp_path, "init", "-q")
    for layer in ("core", "fabric"):
        package = repo_root / "src" / "polisyos" / layer
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("PUBLIC = 1\n", encoding="utf-8")
        (package / "README.md").write_text("Public contract version 1.\n", encoding="utf-8")
    impact_note = repo_root / check_docs_gate.IMPACT_NOTE
    impact_note.parent.mkdir(parents=True)
    impact_note.write_text("# Existing impact notes\n", encoding="utf-8")
    _git_checkout(tmp_path, "add", "--", "policy-engine")
    _git_checkout(tmp_path, "commit", "-qm", "Establish both package contracts")
    base = _git_checkout(tmp_path, "rev-parse", "HEAD")
    for layer in ("core", "fabric"):
        package = repo_root / "src" / "polisyos" / layer
        (package / "__init__.py").write_text("PUBLIC = 2\n", encoding="utf-8")
    core_readme = repo_root / "src/polisyos/core/README.md"
    core_readme.write_text("Public contract version 2.\n", encoding="utf-8")
    _git_checkout(tmp_path, "add", "--", "policy-engine")
    _git_checkout(tmp_path, "commit", "-qm", "Update two facades and one contract")
    return repo_root, base


@pytest.mark.parametrize(
    ("ref_args", "diagnostic"),
    [
        (("--base-ref", "absent-branch"), "absent-branch"),
        (("--base-ref", ""), "base"),
        (("--base-ref", "0" * 40), "new ref"),
        (("--head-ref", "absent-head", "--base-ref", "HEAD"), "absent-head"),
    ],
)
def test_registered_docs_gate_refuses_unestablished_git_window(
    docs_gate_change_window: tuple[Path, str],
    ref_args: tuple[str, ...],
    diagnostic: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_root, _ = docs_gate_change_window

    exit_code = cli_main(
        ["validation", "check-docs-gate", "--repo-root", str(repo_root), *ref_args]
    )

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "git_diff_unavailable" in captured.out
    assert diagnostic in captured.out
    assert "no docs-sensitive D6 rules" not in captured.out


def test_registered_docs_gate_keeps_explicit_paths_and_a_valid_empty_git_window(
    docs_gate_change_window: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    repo_root, _ = docs_gate_change_window
    command = ["validation", "check-docs-gate", "--repo-root", str(repo_root)]

    assert cli_main([*command, "--base-ref", "HEAD"]) == 0
    assert "- changed files: 0" in capsys.readouterr().out

    assert (
        cli_main([*command, "--base-ref", "absent-branch", "--changed-path", "pyproject.toml"]) == 0
    )
    assert "- changed files: 1" in capsys.readouterr().out


def test_git_window_uses_only_the_selected_product_changes(
    docs_gate_change_window: tuple[Path, str],
) -> None:
    repo_root, base = docs_gate_change_window
    product_file = "docs/untracked.md"
    (repo_root / product_file).write_text("# Untracked\n", encoding="utf-8")
    (repo_root.parent / "outside.md").write_text("# Outside\n", encoding="utf-8")

    assert check_docs_gate.load_changed_paths(repo_root, base_ref=None, head_ref="HEAD") == (
        product_file,
    )
    assert check_docs_gate.load_changed_paths(repo_root, base_ref=base, head_ref="HEAD") == (
        "src/polisyos/core/README.md",
        "src/polisyos/core/__init__.py",
        "src/polisyos/fabric/__init__.py",
    )


def test_registered_docs_gate_requires_readme_for_each_changed_facade(
    docs_gate_change_window: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_root, base = docs_gate_change_window
    monkeypatch.setattr(check_docs_gate, "_run_gate_commands", lambda *_: [])
    command = ["validation", "check-docs-gate", "--repo-root", str(repo_root)]

    assert cli_main([*command, "--base-ref", base]) == 1
    report = capsys.readouterr().out
    assert "[readme_freshness]" in report
    assert "Missing: `src/polisyos/fabric/README.md`" in report

    changed = (
        "src/polisyos/core/__init__.py",
        "src/polisyos/fabric/__init__.py",
        "src/polisyos/core/README.md",
        check_docs_gate.IMPACT_NOTE,
    )
    arguments = [value for path in changed for value in ("--changed-path", path)]
    assert cli_main([*command, *arguments]) == 0
    assert "Docs drift gate passed." in capsys.readouterr().out

    (repo_root / check_docs_gate.IMPACT_NOTE).unlink()
    _git_checkout(repo_root, "add", "-u", "--", check_docs_gate.IMPACT_NOTE)
    _git_checkout(repo_root, "commit", "-qm", "Remove the old impact notes")
    assert cli_main([*command, "--base-ref", base]) == 1
    assert "Missing: `src/polisyos/fabric/README.md`" in capsys.readouterr().out
    assert cli_main([*command, *arguments]) == 1
    assert "Missing: `src/polisyos/fabric/README.md`" in capsys.readouterr().out
    (repo_root / check_docs_gate.IMPACT_NOTE).write_text("# Untracked note\n", encoding="utf-8")
    assert cli_main([*command, "--base-ref", base]) == 1
    assert "Missing: `src/polisyos/fabric/README.md`" in capsys.readouterr().out

    fabric_readme = "src/polisyos/fabric/README.md"
    (repo_root / fabric_readme).write_text("Public contract version 2.\n", encoding="utf-8")
    _git_checkout(repo_root, "add", "--", fabric_readme)
    _git_checkout(repo_root, "commit", "-qm", "Update the second package contract")
    assert cli_main([*command, "--base-ref", base]) == 0
    assert "Docs drift gate passed." in capsys.readouterr().out

    (repo_root / fabric_readme).unlink()
    _git_checkout(repo_root, "add", "-u", "--", fabric_readme)
    _git_checkout(repo_root, "commit", "-qm", "Remove the second package contract")
    assert cli_main([*command, "--base-ref", base]) == 1
    assert "Missing: `src/polisyos/fabric/README.md`" in capsys.readouterr().out
    (repo_root / fabric_readme).write_text("# Untracked README\n", encoding="utf-8")
    assert cli_main([*command, "--base-ref", base]) == 1
    assert "Missing: `src/polisyos/fabric/README.md`" in capsys.readouterr().out


def test_facade_docs_use_nearest_readme_in_the_requested_checkout(
    docs_gate_change_window: tuple[Path, str],
) -> None:
    repo_root, _ = docs_gate_change_window
    nested_readme = "src/polisyos/core/nested/README.md"
    (repo_root / nested_readme).parent.mkdir()
    changed = ("src/polisyos/core/nested/__init__.py", "src/polisyos/core/README.md")

    assert build_gate_plan(changed, repo_root=repo_root).findings == ()

    (repo_root / nested_readme).write_text("Nested package contract.\n", encoding="utf-8")
    (finding,) = build_gate_plan(changed, repo_root=repo_root).findings
    assert finding.rule_id == "readme_freshness"
    assert f"Missing: `{nested_readme}`" in finding.message


def test_runtime_http_openapi_snapshot_counts_as_runtime_evidence() -> None:
    plan = build_gate_plan(
        (
            "src/polisyos/runtime/http/app.py",
            "schemas/runtime_api_v1.openapi.json",
        )
    )

    assert "runtime_api" in _command_keys(plan)
    assert "runtime_api_evidence" not in _finding_ids(plan)


def test_docstring_gate_scopes_non_facade_changes_to_leaf_modules() -> None:
    plan = build_gate_plan(
        (
            "src/polisyos/runtime/http/app.py",
            "src/polisyos/scientist/governance/pass_entrypoints.py",
            "schemas/runtime_api_v1.openapi.json",
        )
    )
    docstring_command = next(
        command for command in plan.commands if command.key == "semantic_docstrings"
    )

    assert "polisyos.runtime.http.app" in docstring_command.argv
    assert "polisyos.runtime" not in docstring_command.argv
    assert "polisyos.runtime.http" not in docstring_command.argv
    assert "polisyos.scientist.governance.pass_entrypoints" not in docstring_command.argv


def test_facade_changes_require_guardrails_docstrings_and_matching_readme() -> None:
    missing_readme = build_gate_plan(("src/polisyos/runtime/__init__.py",))
    with_readme = build_gate_plan(
        (
            "src/polisyos/runtime/__init__.py",
            "src/polisyos/runtime/README.md",
        )
    )

    assert {"public_surface", "semantic_docstrings"} <= _command_keys(missing_readme)
    assert "readme_freshness" in _finding_ids(missing_readme)
    assert "readme_freshness" not in _finding_ids(with_readme)

    docstring_command = next(
        command for command in with_readme.commands if command.key == "semantic_docstrings"
    )
    assert "--module-prefix" in docstring_command.argv
    assert "polisyos.runtime" in docstring_command.argv


def test_security_sensitive_changes_require_docs_and_runbook_evidence() -> None:
    missing_evidence = build_gate_plan(("src/polisyos/core/security/authz.py",))
    with_evidence = build_gate_plan(
        (
            "src/polisyos/core/security/authz.py",
            "docs/reference/security-compliance.md",
            "docs/runbooks/key-rotation.md",
        )
    )

    assert {"security_docs", "security_runbooks"} <= _finding_ids(missing_evidence)
    assert "security_docs" not in _finding_ids(with_evidence)
    assert "security_runbooks" not in _finding_ids(with_evidence)


@pytest.mark.parametrize(
    "path",
    [
        "tools/research/demos/run_mechanism_design.py",
        "tools/devx/workspace/assign_candidate.py",
        "tools/design/check-composition-rules.ts",
    ],
)
def test_security_gate_does_not_match_security_terms_inside_unrelated_words(path: str) -> None:
    plan = build_gate_plan((path,))

    assert "security_docs" not in _finding_ids(plan)
    assert "security_runbooks" not in _finding_ids(plan)


@pytest.mark.parametrize(
    "path",
    [
        "src/polisyos/runtime/http/routes/auth.py",
        "src/polisyos/fabric/storage/tenant_cas.py",
        "src/polisyos/core/audit/verifier.py",
        "src/polisyos/core/artifacts/signing.py",
        "tools/devx/foundry/update_signature_baseline.py",
        "src/polisyos/data_forge/read_api/compliance.py",
    ],
)
def test_security_gate_keeps_lexical_security_path_tokens(path: str) -> None:
    plan = build_gate_plan((path,))

    assert "security_docs" in _finding_ids(plan)
    assert "security_runbooks" in _finding_ids(plan)


def test_frontend_api_client_changes_run_contract_check_and_require_docs() -> None:
    missing_docs = build_gate_plan(("packages/runtime-api-client/canonicalRuntimeApiClient.ts",))
    with_docs = build_gate_plan(
        (
            "packages/runtime-api-client/canonicalRuntimeApiClient.ts",
            "packages/runtime-api-client/README.md",
        )
    )

    assert "runtime_api" in _command_keys(missing_docs)
    assert "frontend_docs" in _finding_ids(missing_docs)
    assert "runtime_api" in _command_keys(with_docs)
    assert "frontend_docs" not in _finding_ids(with_docs)


def test_production_quality_maturity_reference_is_published_in_nav() -> None:
    nav_source = REPO_ROOT / "architecture" / "tooling" / "mkdocs" / "nav" / "30-reference.yml"

    assert (
        "Production Quality Maturity: reference/runtime/production-quality-maturity.md"
        in nav_source.read_text(encoding="utf-8")
    )


def test_docs_accuracy_rejects_planning_docs_in_nav(tmp_path: Path) -> None:
    repo_root = tmp_path
    docs_root = repo_root / "docs"
    docs_root.mkdir()
    (repo_root / "mkdocs.yml").write_text(
        "\n".join(
            [
                "site_name: Demo",
                "nav:",
                "  - Planning: SCIENTIST_AUDIT_REMEDIATION_PLAN.md",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (docs_root / "SCIENTIST_AUDIT_REMEDIATION_PLAN.md").write_text("# Plan\n", encoding="utf-8")

    if check_docs_accuracy.yaml is None:
        pytest.skip("PyYAML is not installed in this test environment")

    _, violations = check_docs_accuracy.published_docs_config(repo_root)

    assert any("planning/remediation document" in violation.message for violation in violations)


def test_docs_accuracy_follows_mkdocs_inherit_for_published_nav(tmp_path: Path) -> None:
    repo_root = tmp_path
    docs_root = repo_root / "docs" / "reference"
    generated_config = repo_root / "architecture" / "tooling" / "mkdocs" / "generated.yml"
    docs_root.mkdir(parents=True)
    generated_config.parent.mkdir(parents=True)
    (repo_root / "mkdocs.yml").write_text(
        "INHERIT: architecture/tooling/mkdocs/generated.yml\n",
        encoding="utf-8",
    )
    (docs_root / "generated-artifacts.md").write_text(
        "# Generated Artifacts\n\nCanonical regeneration commands:\n",
        encoding="utf-8",
    )
    generated_config.write_text(
        "\n".join(
            [
                "site_name: Demo",
                "site_url: https://example.test/docs/",
                "nav:",
                "  - Reference:",
                "      - reference/generated-artifacts.md",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    if check_docs_accuracy.yaml is None:
        pytest.skip("PyYAML is not installed in this test environment")

    config, violations = check_docs_accuracy.published_docs_config(repo_root)

    assert violations == []
    assert config.site_url == "https://example.test/docs/"
    assert (docs_root / "generated-artifacts.md").resolve() in config.published_files


def test_docs_accuracy_treats_not_in_nav_as_publishable(tmp_path: Path) -> None:
    repo_root = tmp_path
    docs_root = repo_root / "docs" / "reference"
    generated_config = repo_root / "architecture" / "tooling" / "mkdocs" / "generated.yml"
    docs_root.mkdir(parents=True)
    generated_config.parent.mkdir(parents=True)
    (repo_root / "mkdocs.yml").write_text(
        "INHERIT: architecture/tooling/mkdocs/generated.yml\n",
        encoding="utf-8",
    )
    (docs_root / "generated-artifacts.md").write_text(
        "# Generated Artifacts\n\nCanonical regeneration commands:\n",
        encoding="utf-8",
    )
    generated_config.write_text(
        "\n".join(
            [
                "site_name: Demo",
                "not_in_nav: |",
                "  reference/generated-artifacts.md",
                "nav:",
                "  - Reference:",
                "      - reference/index.md",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (docs_root / "index.md").write_text("# Reference\n", encoding="utf-8")

    if check_docs_accuracy.yaml is None:
        pytest.skip("PyYAML is not installed in this test environment")

    config, violations = check_docs_accuracy.published_docs_config(repo_root)

    assert violations == []
    assert (docs_root / "generated-artifacts.md").resolve() in config.published_files


def test_docs_command_check_fails_on_drift(tmp_path: Path, capsys) -> None:
    output = tmp_path / "tools-reference.md"
    output.write_text("stale\n", encoding="utf-8")

    exit_code = cli_main(["docs", "--check", "--output", str(output)])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "Generated docs drift detected" in captured.err


def test_docstring_filter_scopes_subjects_to_requested_prefixes(tmp_path: Path) -> None:
    matching = DocstringSubject(
        ref=TargetRef(module="polisyos.runtime.http.app", qualname="create_runtime_api_app"),
        file_path=tmp_path / "runtime.py",
        lineno=1,
        kind="function",
        source="facade",
        docstring="Create the runtime API app for tests.",
        pragma_allowed=False,
    )
    non_matching = DocstringSubject(
        ref=TargetRef(
            module="polisyos.foundry._internal.quickstart", qualname="QuickstartRunResult"
        ),
        file_path=tmp_path / "foundry.py",
        lineno=1,
        kind="class",
        source="docs:reference/foundry/compile-execute.md",
        docstring="Result of a foundry quickstart run.",
        pragma_allowed=False,
    )

    filtered = filter_subjects_by_prefix(
        [matching, non_matching],
        ["polisyos.runtime", "polisyos.runtime.http"],
    )

    assert filtered == [matching]


def test_docstring_quality_resolves_reexported_submodule_without_recursion(
    tmp_path: Path,
) -> None:
    src_root = tmp_path / "src"
    docs_root = tmp_path / "docs" / "reference"
    package_root = src_root / "polisyos" / "example"
    docs_root.mkdir(parents=True)
    package_root.mkdir(parents=True)
    (src_root / "polisyos" / "__init__.py").write_text(
        '"""Root package used by the docstring-quality regression test."""\n',
        encoding="utf-8",
    )
    (package_root / "__init__.py").write_text(
        '"""Example facade package."""\nfrom . import foo\n\n__all__ = [\'foo\']\n',
        encoding="utf-8",
    )
    (package_root / "foo.py").write_text(
        '"""Foo submodule with semantic documentation."""\n',
        encoding="utf-8",
    )

    subjects = inspect_public_subjects(docs_root=docs_root, src_root=src_root)

    assert any(subject.ref.fqname == "polisyos.example.foo" for subject in subjects)


def test_docs_selector_prunes_excluded_subtrees_before_walking_and_keeps_included_boundary(
    tmp_path: Path, monkeypatch
) -> None:
    import os

    import mkdocs.structure.files as mkdocs_files

    docs_root = tmp_path / "docs"
    research = docs_root / "research"
    (docs_root / "reference").mkdir(parents=True)
    (research / "deep").mkdir(parents=True)
    (docs_root / "index.md").write_text("# Index\n", encoding="utf-8")
    (docs_root / "reference" / "boundary.md").write_text("# Boundary\n", encoding="utf-8")
    (docs_root / "reference" / "unlisted.md").write_text("# Unlisted\n", encoding="utf-8")
    (docs_root / ".hidden.md").write_text("# Hidden\n", encoding="utf-8")
    (docs_root / ".hidden").mkdir()
    (docs_root / ".hidden" / "secret.md").write_text("# Secret\n", encoding="utf-8")
    for group in range(12):
        folder = research / "deep" / f"group-{group:02d}"
        folder.mkdir()
        for index in range(24):
            (folder / f"record-{index:02d}.md").write_text("# excluded\n", encoding="utf-8")
    loop = research / "deep" / "loop"
    try:
        loop.symlink_to(research, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks are unavailable: {exc}")

    (tmp_path / "mkdocs.yml").write_text(
        "site_name: Demo\n"
        "nav:\n"
        "  - index.md\n"
        "  - reference/boundary.md\n"
        "not_in_nav: |\n"
        "  reference/unlisted.md\n"
        "exclude_docs: |\n"
        "  research/**\n",
        encoding="utf-8",
    )

    real_walk = os.walk
    visited: list[str] = []

    def guarded_walk(top, *args, **kwargs):
        for source_dir, dirnames, filenames in real_walk(top, *args, **kwargs):
            source_path = Path(source_dir).resolve()
            if Path(top).resolve() == docs_root.resolve():
                assert not source_path.is_relative_to(research.resolve())
                visited.append(source_path.relative_to(docs_root.resolve()).as_posix())
            yield source_dir, dirnames, filenames

    monkeypatch.setattr(mkdocs_files.os, "walk", guarded_walk)
    config, violations = check_docs_accuracy.published_docs_config(tmp_path)

    assert violations == []
    assert set(config.published_files) == {
        (docs_root / "index.md").resolve(),
        (docs_root / "reference" / "boundary.md").resolve(),
        (docs_root / "reference" / "unlisted.md").resolve(),
    }
    assert config.not_in_nav_files == ((docs_root / "reference" / "unlisted.md").resolve(),)
    assert config.selection_summary["directory_pruning_enabled"] is True
    assert config.selection_summary["pruned_directories"] == 2
    assert config.selection_summary["pruned_directory_paths"] == [".hidden", "research"]
    assert config.selection_summary["traversed_parent_membership"] == [
        {
            "parent": ".",
            "child_directories_before_pruning": [".hidden", "reference", "research"],
        },
        {"parent": "reference", "child_directories_before_pruning": []},
    ]
    assert "files under traversed directories only" in config.selection_summary["enumeration_scope"]
    assert "included MkDocs files only" in config.selection_summary["containment_scope"]
    assert "research" not in visited
    assert "reference" in visited


def test_pruned_docs_walk_matches_mkdocs_on_negated_rules_and_inclusion_edges(
    tmp_path: Path,
) -> None:
    from mkdocs.config import load_config
    from mkdocs.structure.files import get_files

    docs_root = tmp_path / "docs"
    (docs_root / "private").mkdir(parents=True)
    (docs_root / "nested").mkdir()
    (docs_root / "index.md").write_text("# Index\n", encoding="utf-8")
    (docs_root / "README.md").write_text("# Readme landing page\n", encoding="utf-8")
    (docs_root / "private" / "hidden.md").write_text("# Hidden\n", encoding="utf-8")
    (docs_root / "private" / "published.md").write_text("# Published\n", encoding="utf-8")
    (docs_root / "nested" / "unlisted.md").write_text("# Not in nav\n", encoding="utf-8")
    (docs_root / ".hidden.md").write_text("# Hidden\n", encoding="utf-8")
    mkdocs_path = tmp_path / "mkdocs.yml"
    mkdocs_path.write_text(
        "site_name: Demo\n"
        "nav:\n"
        "  - index.md\n"
        "  - private/published.md\n"
        "not_in_nav: |\n"
        "  nested/unlisted.md\n"
        "exclude_docs: |\n"
        "  private/**\n",
        encoding="utf-8",
    )

    config = load_config(config_file=str(mkdocs_path))
    expected = get_files(config)
    actual, pruned_directory_paths, _, pruning_enabled = (
        check_docs_accuracy._get_files_pruning_excluded_dirs(config)
    )

    def published_signature(files):
        return {(file.src_uri, file.dest_uri) for file in files if file.inclusion.is_included()}

    def complete_signature(files):
        return {(file.src_uri, file.dest_uri, file.inclusion) for file in files}

    assert published_signature(actual) == published_signature(expected)
    assert pruning_enabled is True
    assert pruned_directory_paths == ("private",)

    mkdocs_path.write_text(
        "site_name: Demo\n"
        "nav:\n"
        "  - index.md\n"
        "  - private/published.md\n"
        "not_in_nav: |\n"
        "  nested/unlisted.md\n"
        "exclude_docs: |\n"
        "  private/**\n"
        "  !private/published.md\n",
        encoding="utf-8",
    )

    config = load_config(config_file=str(mkdocs_path))
    expected = get_files(config)
    actual, pruned_directory_paths, _, pruning_enabled = (
        check_docs_accuracy._get_files_pruning_excluded_dirs(config)
    )

    assert complete_signature(actual) == complete_signature(expected)
    assert pruning_enabled is False
    assert pruned_directory_paths == ()


def test_docs_selector_refuses_included_symlink_outside_docs_root(tmp_path: Path) -> None:
    docs_root = tmp_path / "docs"
    docs_root.mkdir()
    outside_file = tmp_path / "outside.md"
    outside_file.write_text("# Outside\n", encoding="utf-8")
    linked_file = docs_root / "linked.md"
    try:
        linked_file.symlink_to(outside_file)
    except OSError as exc:
        pytest.skip(f"file symlinks are unavailable: {exc}")
    (tmp_path / "mkdocs.yml").write_text(
        "site_name: Demo\nnav:\n  - linked.md\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="resolves outside the repository docs root"):
        check_docs_accuracy.published_docs_config(tmp_path)


@pytest.mark.parametrize(
    "path",
    [
        "src/polisyos/runtime/http/services/human_decision_contracts.py",
        "src/polisyos/runtime/http/routes/human_decisions.py",
        "schemas/runtime_api_v1.openapi.json",
        "src/polisyos/core/contracts/owned_attempt_anchor.py",
        "src/polisyos/core/artifacts/manifest.py",
        "src/polisyos/core/artifacts/ids.py",
        "tools/quality/validation/docs_semantic_contracts.py",
        "src/polisyos/core/contracts/migration.py",
        "src/polisyos/runtime/persistence/migration.py",
        "src/polisyos/fabric/data_plane/record_session_migration.py",
        "src/polisyos/fabric/data_plane/replay_store.py",
        "ops/migrations/migration-contracts.toml",
    ],
)
def test_contract_owner_changes_run_docs_content_check_and_strict_build(path: str) -> None:
    plan = build_gate_plan((path,))
    keys = _command_keys(plan)

    assert {"docs_accuracy", "strict_docs_build"} <= keys
    if path == "schemas/runtime_api_v1.openapi.json":
        assert "runtime_api" in keys


def test_openapi_contract_closure_includes_transitive_status_semantics() -> None:
    document = {
        "paths": {
            docs_semantic_contracts.HUMAN_GATE_ROUTE: {
                "get": {
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/HumanDecisionGateResponse"
                                    }
                                }
                            }
                        }
                    }
                }
            }
        },
        "components": {
            "schemas": {
                "HumanDecisionGateResponse": {
                    "type": "object",
                    "properties": {
                        "tenant_id": {"type": "string"},
                        "source_ref": {"type": "string"},
                        "resolved_at": {"type": "string", "format": "date-time"},
                        "status": {"$ref": "#/components/schemas/GateStatus"},
                        "operational_authority": {"const": False},
                    },
                    "x-policyos": {
                        "contract": "gate.v1",
                        "purpose": "review_projection",
                        "audience": ["reviewer"],
                        "tenant": "tenant_id",
                        "provenance": ["source_ref"],
                        "resolution_time": "resolved_at",
                        "decision_status": "status",
                        "authority": "operational_authority",
                    },
                },
                "GateStatus": {"type": "string", "enum": ["blocked", "available"]},
            }
        },
    }

    payload, _ = docs_semantic_contracts.openapi_contract(document)

    assert payload["referenced_components"]["GateStatus"]["enum"] == [
        "blocked",
        "available",
    ]


def test_contract_markdown_preserves_schema_and_literal_python_paths() -> None:
    """A rendered contract must preserve the same identifiers and complete JSON."""
    markdown = pytest.importorskip("markdown")
    schema = {"value": {"enum": ["blocked", "x < y & z"]}}
    path = "src/polisyos/ir/migrations/__init__.py"
    details = docs_semantic_contracts._schema_details("Contract", schema)
    table = docs_semantic_contracts._table(("Source file",), [(path,)])
    page = markdown.markdown(
        f"{details}\n\n{table}", extensions=["md_in_html", "fenced_code", "tables"]
    )
    assert "<summary>Contract</summary>" in page
    assert f"<code>{path}</code>" in page
    start = '<code class="language-json">'
    assert start in page
    rendered = page.split(start, 1)[1].split("</code>", 1)[0]
    assert json.loads(unescape(rendered)) == schema


def test_stale_generated_content_fails_when_headings_and_links_are_unchanged() -> None:
    expected = "\n".join(
        (
            "<!-- BEGIN POLICYOS GENERATED: schema -->",
            "### Human-decision gate response contract",
            "See [the API](runs.md).",
            "```json",
            '{"status":{"enum":["blocked","available"]}}',
            "```",
            "<!-- END POLICYOS GENERATED: schema -->",
        )
    ).replace("`", chr(96))
    stale = expected.replace('["blocked","available"]', '["blocked","publishable"]')

    issue = docs_semantic_contracts.block_mismatch(stale, "schema", expected)

    assert issue is not None
    assert "stale" in issue[1]
    assert "Human-decision gate response contract" in stale
    assert "[the API](runs.md)" in stale


def test_docs_accuracy_contract_caller_rejects_stale_generated_content(
    tmp_path: Path, monkeypatch
) -> None:
    blocks = {
        docs_semantic_contracts.RUNS_PAGE: "\n".join(
            (
                "<!-- BEGIN POLICYOS GENERATED: human-decision-gate-schema -->",
                "### Human-decision gate response contract",
                "Response field status has enum blocked, available.",
                "<!-- END POLICYOS GENERATED: human-decision-gate-schema -->",
            )
        ),
        docs_semantic_contracts.GUIDE_PAGE: "\n".join(
            (
                "<!-- BEGIN POLICYOS GENERATED: human-decision-gate-client-migration -->",
                "## Human-decision gate response compatibility",
                "The response is a review projection.",
                "<!-- END POLICYOS GENERATED: human-decision-gate-client-migration -->",
            )
        ),
        docs_semantic_contracts.RUNBOOK_PAGE: "\n".join(
            (
                "<!-- BEGIN POLICYOS GENERATED: migration-receipt-lifecycle -->",
                "## Current migration contract and receipt",
                "The selected rule does not activate the target.",
                "<!-- END POLICYOS GENERATED: migration-receipt-lifecycle -->",
            )
        ),
    }
    for relative, block in blocks.items():
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(block + "\n", encoding="utf-8")
    trigger = tmp_path / docs_semantic_contracts.OPENAPI
    trigger.parent.mkdir(parents=True, exist_ok=True)
    trigger.write_text("selected\n", encoding="utf-8")
    monkeypatch.setattr(
        docs_semantic_contracts,
        "build_generated_contract_blocks",
        lambda _root: (blocks, {"selected": True, "source_manifest": []}),
    )

    page = tmp_path / docs_semantic_contracts.RUNS_PAGE
    page.write_text(
        page.read_text(encoding="utf-8").replace("blocked, available", "blocked, publishable"),
        encoding="utf-8",
    )
    receipt, violations = docs_semantic_contracts.check_generated_contract_docs(
        tmp_path,
        {
            tmp_path / docs_semantic_contracts.RUNS_PAGE,
            tmp_path / docs_semantic_contracts.GUIDE_PAGE,
            tmp_path / docs_semantic_contracts.RUNBOOK_PAGE,
        },
    )

    assert receipt["selected"] is True
    assert len(violations) == 1
    assert "human-decision-gate-schema" in violations[0][2]
