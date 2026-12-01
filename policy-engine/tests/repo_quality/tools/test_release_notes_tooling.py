from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tools.ops_runners.release import check_release_version
from tools.ops_runners.release.build_release_notes import (
    main as build_release_notes_main,
)
from tools.ops_runners.release.build_release_notes import (
    render_release_notes,
    structured_compatibility_changes,
    validate_required_curated_sections,
)
from tools.ops_runners.release.check_release_version import resolve_release_fragments_dir

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_validate_required_curated_sections_accepts_complete_snapshot() -> None:
    fragments = [
        {
            "type": "changed",
            "summary": "Release pipeline update.",
            "compatibility": "Require the new required checks.",
            "migration": "Move legacy workflow usage to the canonical set.",
            "api": "No public API changes.",
            "limitations": "Protected environments must exist.",
        }
    ]

    counts = validate_required_curated_sections(
        fragments,
        ["compatibility", "migration", "api", "limitations"],
    )

    assert counts["compatibility"] == 1
    assert counts["migration"] == 1
    assert counts["api"] == 1
    assert counts["limitations"] == 1


def test_validate_required_curated_sections_rejects_missing_required_content() -> None:
    fragments = [
        {
            "type": "changed",
            "summary": "Release pipeline update.",
            "compatibility": "Require the new required checks.",
            "migration": "",
            "api": "No public API changes.",
            "limitations": "Protected environments must exist.",
        }
    ]

    with pytest.raises(ValueError, match="Migration Notes"):
        validate_required_curated_sections(
            fragments,
            ["compatibility", "migration", "api", "limitations"],
        )


def test_resolve_release_fragments_dir_uses_immutable_version_snapshot(tmp_path: Path) -> None:
    release_root = tmp_path / "releases"
    version_dir = release_root / "1.2.3"
    version_dir.mkdir(parents=True)

    assert resolve_release_fragments_dir("1.2.3", release_root) == version_dir

    with pytest.raises(SystemExit, match="Stage a versioned snapshot"):
        resolve_release_fragments_dir("9.9.9", release_root)


@pytest.mark.parametrize("tag", ["v1.2.3;echo injected", "v1.2.3\nother=value", "${{ inputs.tag }}"])
def test_release_tag_validator_rejects_shell_and_output_injection(tag: str) -> None:
    with pytest.raises(SystemExit, match=r"vMAJOR\.MINOR\.PATCH"):
        check_release_version._validate_tag(tag)


def test_release_fragment_snapshot_is_staged_transferred_and_verified_by_fresh_consumer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_dir = tmp_path / "source" / "release-fragments" / "unreleased"
    source_dir.mkdir(parents=True)
    (source_dir / "release-control.toml").write_text(
        'id = "release-control"\n'
        'title = "Release control"\n'
        'type = "changed"\n'
        'owner = "team-release"\n'
        'summary = "Bind release inputs to their selected source."\n'
        'evidence = ["tests/repo_quality/tools/test_release_notes_tooling.py"]\n'
        'compatibility = "No release-fragment format change."\n'
        'migration = "No operator migration is required."\n'
        'api = "No public API change."\n'
        'limitations = "Hosted tag protection remains separately configured."\n',
        encoding="utf-8",
    )
    prepared_root = tmp_path / "prepare" / "release-fragments"
    subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "tools/ops_runners/release/stage_release_snapshot.py"),
            "--version",
            "1.2.3",
            "--source-dir",
            str(source_dir),
            "--release-root",
            str(prepared_root),
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    prepared_snapshot = prepared_root / "1.2.3"
    count, digest = check_release_version.release_fragment_identity(prepared_snapshot)
    assert count == 1

    consumer_root = tmp_path / "consumer" / "release-fragments"
    consumer_snapshot = consumer_root / "1.2.3"
    consumer_snapshot.parent.mkdir(parents=True)
    shutil.copytree(prepared_snapshot, consumer_snapshot)
    assert check_release_version.release_fragment_identity(consumer_snapshot) == (count, digest)

    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nversion = "1.2.3"\n', encoding="utf-8")
    package_json = tmp_path / "package.json"
    package_json.write_text('{"version":"1.2.3"}\n', encoding="utf-8")
    common_args = [
        "check_release_version.py",
        "--tag",
        "v1.2.3",
        "--pyproject",
        str(pyproject),
        "--package-json",
        str(package_json),
        "--release-fragments-root",
        str(consumer_root),
        "--expected-fragment-count",
        str(count),
        "--expected-fragment-sha256",
        digest,
        "--github-output",
        str(tmp_path / "version-output.txt"),
    ]
    monkeypatch.setattr(sys, "argv", common_args)
    assert check_release_version.main() == 0
    version_outputs = dict(
        line.split("=", maxsplit=1)
        for line in (tmp_path / "version-output.txt").read_text(encoding="utf-8").splitlines()
    )
    assert version_outputs["fragments_dir"] == str(consumer_snapshot.resolve())
    assert version_outputs["fragment_count"] == "1"
    assert version_outputs["fragment_sha256"] == digest

    notes_path = tmp_path / "notes.md"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build_release_notes.py",
            "--version",
            "1.2.3",
            "--fragments-dir",
            str(consumer_snapshot),
            "--require-curated-sections",
            "compatibility",
            "migration",
            "api",
            "limitations",
            "--output",
            str(notes_path),
        ],
    )
    assert build_release_notes_main() == 0
    assert "Bind release inputs to their selected source." in notes_path.read_text(
        encoding="utf-8"
    )

    notes_job_output = tmp_path / "notes-job-output.txt"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "check_release_version.py",
            "--release-notes-file",
            str(notes_path),
            "--github-output",
            str(notes_job_output),
        ],
    )
    assert check_release_version.main() == 0
    notes_digest = dict(
        line.split("=", maxsplit=1)
        for line in notes_job_output.read_text(encoding="utf-8").splitlines()
    )["notes_sha256"]

    downloaded_notes = tmp_path / "publish" / "release-notes.md"
    downloaded_notes.parent.mkdir(parents=True)
    shutil.copy2(notes_path, downloaded_notes)
    verify_notes_args = [
        "check_release_version.py",
        "--release-notes-file",
        str(downloaded_notes),
        "--expected-notes-sha256",
        notes_digest,
    ]
    monkeypatch.setattr(sys, "argv", verify_notes_args)
    assert check_release_version.main() == 0
    downloaded_notes.write_text(
        downloaded_notes.read_text(encoding="utf-8") + "mutated\n", encoding="utf-8"
    )
    monkeypatch.setattr(sys, "argv", verify_notes_args)
    with pytest.raises(SystemExit, match="digest does not match"):
        check_release_version.main()
    downloaded_notes.unlink()
    monkeypatch.setattr(sys, "argv", verify_notes_args)
    with pytest.raises(SystemExit, match="missing or not regular"):
        check_release_version.main()

    (consumer_snapshot / "release-control.toml").write_text(
        (consumer_snapshot / "release-control.toml").read_text(encoding="utf-8")
        + "# mutation\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", common_args)
    with pytest.raises(SystemExit, match="snapshot digest changed"):
        check_release_version.main()

    shutil.rmtree(consumer_snapshot)
    monkeypatch.setattr(sys, "argv", common_args)
    with pytest.raises(SystemExit, match="snapshot is missing"):
        check_release_version.main()


def test_git_backed_stage_ignores_untracked_and_ignored_release_fragments(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    source_dir = repo / "release-fragments" / "unreleased"
    source_dir.mkdir(parents=True)

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    committed = (
        'id = "committed-release"\n'
        'title = "Committed release"\n'
        'type = "changed"\n'
        'owner = "team-release"\n'
        'summary = "Only committed bytes enter the release snapshot."\n'
        'evidence = ["tests/repo_quality/tools/test_release_notes_tooling.py"]\n'
        'compatibility = "Committed compatibility note."\n'
        'migration = "Committed migration note."\n'
        'api = "Committed API note."\n'
        'limitations = "Committed limitation note."\n'
    )
    (source_dir / "committed.toml").write_text(committed, encoding="utf-8")
    (source_dir / "operator-note.md").write_text("Tracked prose is not a TOML fragment.\n", encoding="utf-8")
    (repo / ".gitignore").write_text("ignored.toml\n", encoding="utf-8")
    git("init", "--quiet")
    git("config", "user.name", "Release Test")
    git("config", "user.email", "release-test@example.invalid")
    git("add", ".gitignore", "release-fragments/unreleased/committed.toml", "release-fragments/unreleased/operator-note.md")
    git("commit", "--quiet", "-m", "committed release fragment")

    (source_dir / "injected.toml").write_text(committed.replace("committed-release", "injected"), encoding="utf-8")
    (source_dir / "ignored.toml").write_text(committed.replace("committed-release", "ignored"), encoding="utf-8")
    release_root = tmp_path / "prepared" / "release-fragments"
    subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "tools/ops_runners/release/stage_release_snapshot.py"),
            "--version",
            "1.2.3",
            "--source-dir",
            "release-fragments/unreleased",
            "--source-git-root",
            str(repo),
            "--release-root",
            str(release_root),
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    staged = release_root / "1.2.3"
    assert sorted(path.name for path in staged.iterdir()) == ["committed.toml"]
    assert (staged / "committed.toml").read_text(encoding="utf-8") == committed


def test_git_backed_stage_refuses_a_committed_symlink_fragment(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    source_dir = repo / "release-fragments" / "unreleased"
    source_dir.mkdir(parents=True)
    external = tmp_path / "external.toml"
    external.write_text('summary = "outside Git"\n', encoding="utf-8")
    (source_dir / "linked.toml").symlink_to(external)

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "--quiet")
    git("config", "user.name", "Release Test")
    git("config", "user.email", "release-test@example.invalid")
    git("add", "release-fragments/unreleased/linked.toml")
    git("commit", "--quiet", "-m", "committed symlink fragment")
    result = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "tools/ops_runners/release/stage_release_snapshot.py"),
            "--version",
            "1.2.3",
            "--source-dir",
            "release-fragments/unreleased",
            "--source-git-root",
            str(repo),
            "--release-root",
            str(tmp_path / "prepared" / "release-fragments"),
        ],
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "not a regular file" in result.stderr


def test_source_binding_handles_lightweight_annotated_and_retargeted_git_tags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "--quiet")
    git("config", "user.name", "Release Test")
    git("config", "user.email", "release-test@example.invalid")
    (repo / "pyproject.toml").write_text('[project]\nversion = "1.2.3"\n', encoding="utf-8")
    (repo / "package.json").write_text('{"version":"1.2.3"}\n', encoding="utf-8")
    (repo / "payload.txt").write_text("source A\n", encoding="utf-8")
    git("add", ".")
    git("commit", "--quiet", "-m", "source A")
    commit_a = git("rev-parse", "HEAD")
    tree_a = git("rev-parse", "HEAD^{tree}")

    git("tag", "v1.2.3")  # lightweight
    assert check_release_version.verify_source_checkout(
        repo, tag="v1.2.3", event_sha=commit_a
    ) == (commit_a, tree_a)

    git("tag", "--delete", "v1.2.3")
    git("tag", "--annotate", "v1.2.3", "--message", "release 1.2.3")
    assert check_release_version.verify_source_checkout(
        repo, tag="v1.2.3", event_sha=commit_a
    ) == (commit_a, tree_a)

    (repo / "payload.txt").write_text("source B\n", encoding="utf-8")
    git("add", "payload.txt")
    git("commit", "--quiet", "-m", "source B with same package version")
    commit_b = git("rev-parse", "HEAD")
    assert tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ] == "1.2.3"
    assert json.loads((repo / "package.json").read_text(encoding="utf-8"))["version"] == "1.2.3"
    with pytest.raises(SystemExit, match="does not resolve to the checked-out"):
        check_release_version.verify_source_checkout(repo, tag="v1.2.3", event_sha=commit_b)

    git("checkout", "--quiet", "--detach", commit_a)
    git("tag", "--force", "v1.2.3", commit_b)
    with pytest.raises(SystemExit, match="does not resolve to the checked-out"):
        check_release_version.verify_source_checkout(
            repo,
            tag="v1.2.3",
            expected_commit=commit_a,
            expected_tree=tree_a,
        )

    git("tag", "--delete", "v1.2.3")
    with pytest.raises(SystemExit, match="Cannot resolve release source"):
        check_release_version.verify_source_checkout(repo, tag="v1.2.3")

    # A fresh consumer receives the prepared SHA/tree directly and need not fetch a tag ref.
    release_root = tmp_path / "fresh-consumer" / "release-fragments"
    fragments_dir = release_root / "1.2.3"
    fragments_dir.mkdir(parents=True)
    (fragments_dir / "one.toml").write_text('summary = "release"\n', encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "check_release_version.py",
            "--tag",
            "v1.2.3",
            "--pyproject",
            str(repo / "pyproject.toml"),
            "--package-json",
            str(repo / "package.json"),
            "--release-fragments-root",
            str(release_root),
            "--source-root",
            str(repo),
            "--event-sha",
            commit_a,
            "--expected-source-commit",
            commit_a,
            "--expected-source-tree",
            tree_a,
        ],
    )
    assert check_release_version.main() == 0


def test_remote_tag_verification_resolves_annotated_target_and_rejects_tree_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commit = "a" * 40
    tree = "b" * 40
    annotation = "c" * 40
    responses = {
        "repos/example/policyos/git/ref/tags/v1.2.3": {
            "object": {"type": "tag", "sha": annotation}
        },
        f"repos/example/policyos/git/tags/{annotation}": {
            "object": {"type": "commit", "sha": commit}
        },
        f"repos/example/policyos/git/commits/{commit}": {"tree": {"sha": tree}},
    }
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> SimpleNamespace:
        calls.append(command)
        endpoint = command[-1]
        return SimpleNamespace(stdout=json.dumps(responses[endpoint]), stderr="")

    monkeypatch.setattr(check_release_version.subprocess, "run", fake_run)
    check_release_version.verify_remote_tag(
        tag="v1.2.3",
        repository="example/policyos",
        expected_commit=commit,
        expected_tree=tree,
    )
    assert len(calls) == 3

    responses["repos/example/policyos/git/ref/tags/v1.2.3"] = {
        "object": {"type": "commit", "sha": commit}
    }
    calls.clear()
    check_release_version.verify_remote_tag(
        tag="v1.2.3",
        repository="example/policyos",
        expected_commit=commit,
        expected_tree=tree,
    )
    assert len(calls) == 2

    responses[f"repos/example/policyos/git/commits/{commit}"] = {
        "tree": {"sha": "d" * 40}
    }
    with pytest.raises(SystemExit, match="no longer resolves"):
        check_release_version.verify_remote_tag(
            tag="v1.2.3",
            repository="example/policyos",
            expected_commit=commit,
            expected_tree=tree,
        )


def test_release_workflow_pins_checkout_and_transfers_fragment_snapshot() -> None:
    workflow_path = REPO_ROOT.parent / ".github/workflows/release.yml"
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]

    prepare = jobs["prepare-release"]
    assert prepare["outputs"].get("fragments_dir") is None
    prepare_checkout = next(
        step for step in prepare["steps"] if step.get("name") == "Checkout repository"
    )
    assert prepare_checkout["with"]["fetch-depth"] == 0
    resolve = next(step for step in prepare["steps"] if step.get("id") == "resolve")
    assert resolve["env"]["INPUT_TAG"] == "${{ inputs.tag }}"
    assert "${{ inputs.tag }}" not in resolve["run"]
    assert '"${BASH_REMATCH[0]}" == "${tag}"' in resolve["run"]
    assert "GITHUB_SHA" in "\n".join(step.get("run", "") for step in prepare["steps"])
    prepare_upload = next(
        step for step in prepare["steps"] if step.get("name") == "Upload immutable release fragment snapshot"
    )
    assert prepare_upload["uses"].startswith("actions/upload-artifact@")
    assert prepare_upload["with"]["name"] == "release-fragment-snapshot"
    stage = next(step for step in prepare["steps"] if step.get("name") == "Stage tag-bound release fragment snapshot")
    assert "--source-git-root \"$GITHUB_WORKSPACE\"" in stage["run"]

    source_jobs = (
        "build-artifacts",
        "release-notes",
        "operability-release-gate",
        "supply-chain-gate",
        "release-canary",
        "sign-artifacts",
        "publish-release",
    )
    for job_name in source_jobs:
        steps = jobs[job_name]["steps"]
        checkout = next(step for step in steps if step.get("name") in {
            "Checkout repository",
            "Checkout prepared release source",
        })
        assert checkout["with"]["ref"] == "${{ needs.prepare-release.outputs.source_commit }}"
        assert any("prepared" in step.get("name", "").lower() for step in steps)

    for job_name, consumer_name in (
        ("release-notes", "Build release notes"),
        ("operability-release-gate", "Verify operability, promotion, and supply-chain gates"),
    ):
        steps = jobs[job_name]["steps"]
        download_index = next(
            index for index, step in enumerate(steps)
            if step.get("uses", "").startswith("actions/download-artifact@")
            and step.get("with", {}).get("name") == "release-fragment-snapshot"
        )
        verification_index = next(
            index for index, step in enumerate(steps)
            if step.get("name") == "Verify transferred release fragment snapshot"
        )
        consumer_index = next(
            index for index, step in enumerate(steps) if step.get("name") == consumer_name
        )
        assert download_index < verification_index < consumer_index
        assert "FRAGMENT_SHA256" in steps[verification_index]["env"]
        assert "FRAGMENT_COUNT" in steps[verification_index]["env"]

    publish_steps = jobs["publish-release"]["steps"]
    publish_index = next(
        index for index, step in enumerate(publish_steps) if step.get("name") == "Publish GitHub release"
    )
    prepublish = publish_steps[publish_index - 1]
    assert prepublish["name"] == "Recheck prepared source and remote tag before publish"
    publish_command = prepublish["run"] + "\n" + publish_steps[publish_index]["run"]
    assert "--verify-remote-tag" in publish_command
    assert "--verify-tag" in publish_command
    assert "--expected-notes-sha256 \"$EXPECTED_NOTES_SHA256\"" in prepublish["run"]
    assert jobs["release-notes"]["outputs"]["notes_sha256"] == (
        "${{ steps.notes-digest.outputs.notes_sha256 }}"
    )


def test_structured_compatibility_changes_render_into_release_notes() -> None:
    fragments = [
        {
            "__path__": "release-fragments/unreleased/example.toml",
            "type": "changed",
            "component": "runtime",
            "summary": "Runtime API compatibility declaration.",
            "compatibility_change": [
                {
                    "id": "runtime-client-regeneration",
                    "change_class": "js-package-api",
                    "impact": "additive",
                    "surface": "public_stable: @polisyos/runtime-api-client",
                    "owner": "team-frontend",
                    "version_owner": "team-frontend",
                    "deprecation_window": "2 minor releases",
                    "release_note": "Generated clients are compatible after regeneration.",
                }
            ],
        }
    ]

    changes = structured_compatibility_changes(fragments)
    notes = render_release_notes("1.2.3", fragments, "2026-05-06")

    assert changes[0]["change_class"] == "js-package-api"
    assert "## Structured Compatibility Changes" in notes
    assert "`js-package-api` / `additive`" in notes


def test_ds9_fragment_separates_python_break_and_generated_addition() -> None:
    path = REPO_ROOT / "release-fragments/unreleased/2026-08-23-ds9-human-decision-integrity.toml"
    fragment = tomllib.loads(path.read_text(encoding="utf-8"))

    assert fragment["generated_client_compatibility"] == "requires_regeneration"
    assert fragment["public_surface_inventory_reviewed"] is True
    assert fragment["migration_docs"]
    assert fragment["runbook_docs"]
    rows = fragment["compatibility_change"]
    assert [(row["change_class"], row["impact"]) for row in rows] == [
        ("python-public-api", "breaking"),
        ("schema-openapi-abi", "additive"),
        ("js-package-api", "additive"),
        ("js-package-api", "additive"),
    ]
    for row in rows:
        assert row["owner"]
        assert row["version_owner"]
        assert row["deprecation_window"]
        assert row["release_note"]
        assert row["migration_docs"]
        assert row["runbook_docs"]
