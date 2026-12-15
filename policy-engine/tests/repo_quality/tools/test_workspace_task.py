"""Exercise workspace assignments through the discovered unified CLI."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from click.testing import CliRunner

import tools.cli as unified_cli
import tools.registry as tool_registry


def _git(root: Path, *args: str, input_data: bytes | None = None) -> bytes:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    result = subprocess.run(
        ["git", "--no-optional-locks", "--literal-pathspecs", "-C", str(root), *args],
        capture_output=True,
        check=False,
        env=env,
        input=input_data,
    )
    if result.returncode:
        raise AssertionError(result.stderr.decode(errors="replace"))
    return result.stdout


def _commit_fixture(root: Path, files: dict[str, bytes]) -> str:
    _git(root, "init", "-b", "main")
    for name, contents in files.items():
        (root / name).write_bytes(contents)
    _git(root, "add", *files)
    _git(
        root,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        "fixture",
    )
    return _git(root, "rev-parse", "HEAD").decode().strip()


def _git_diff_check(root: Path) -> int:
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), "diff", "--check"],
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    return result.returncode


def _tree_state(root: Path) -> dict[str, tuple[str, str]]:
    result = {}
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if ".git" in relative.parts:
            continue
        name = relative.as_posix()
        if path.is_symlink():
            result[name] = ("symlink", os.readlink(path))
        elif path.is_file():
            result[name] = ("file", hashlib.sha256(path.read_bytes()).hexdigest())
    return result


def _git_state(root: Path) -> tuple[str, str, bytes, bytes]:
    head = _git(root, "rev-parse", "--verify", "HEAD").decode().strip()
    index = hashlib.sha256((root / ".git" / "index").read_bytes()).hexdigest()
    return (
        head,
        index,
        _git(root, "show-ref"),
        _git(root, "worktree", "list", "--porcelain", "-z"),
    )


def test_registered_workspace_task_lifecycle_fails_closed(tmp_path, monkeypatch) -> None:
    """One synthetic checkout proves admission, conflict handling, recovery, and closeout."""
    spec = next(
        item for item in tool_registry.specs_for_category("workspace") if item.name == "task"
    )
    assert (spec.module, spec.callable_name) == ("tools.devx.workspace.task", "main")
    assert "task" in unified_cli.cli.commands["workspace"].commands

    from tools.devx.workspace import task

    originals = {
        "alpha.txt": b"alpha original\n",
        "beta.txt": b"beta original\n",
        "foreign.txt": b"owned elsewhere\n",
    }
    root = (tmp_path / "repository").resolve()
    root.mkdir()
    base = _commit_fixture(root, originals)
    # An unrelated owner's uncommitted input must survive the whole exercise.
    foreign_bytes = b"unpublished foreign edit\n"
    (root / "foreign.txt").write_bytes(foreign_bytes)

    stale = tmp_path / "stale-worktree"
    _git(root, "worktree", "add", "--no-checkout", "-b", "codex/stale", str(stale))
    moved_stale = tmp_path / "moved-stale-worktree"
    stale.rename(moved_stale)
    stale_state = _tree_state(moved_stale)

    (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "escape").symlink_to(outside, target_is_directory=True)
    monkeypatch.setenv("PATH", f"{root}/.venv/bin:{Path.home()}/.local/bin:{os.environ['PATH']}")
    monkeypatch.setenv("UV_NO_SYNC", "1")
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "0")
    monkeypatch.setenv("POLISYOS_TOOLS_TIMING_LOG", str(tmp_path / "cli-timing.jsonl"))
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setattr(task.doctor, "PRODUCT_ROOT", root)

    output = tmp_path / "handoffs"
    output.mkdir()
    runner = CliRunner()
    admission = runner.invoke(
        unified_cli.cli,
        [
            "workspace",
            "doctor",
            "--worktree-admission",
            "resume",
            "--path",
            str(root),
            "--branch",
            "main",
            "--base",
            base,
            "--owner",
            "first",
            "--allow",
            "alpha.txt",
        ],
        standalone_mode=False,
    )
    assert admission.return_value == 0, admission.output
    receipt = json.loads(admission.output)
    assert receipt["status"] == "admitted"
    assert any(
        row["worktree"] == str(stale) and not row["path_state"]["exists"]
        for row in receipt["registrations"]
    )
    print(json.dumps({"admission": receipt, "initial": _tree_state(root)}))

    def invoke(
        action: str,
        task_id: str,
        files: tuple[str, ...],
        *,
        expected: str | None = None,
        base_ref: str = base,
        resources: tuple[str, ...] = (),
        checkout: Path = root,
        command: str | None = None,
        exit_code: int = 0,
        summary: bool = False,
        proposal: str | None = None,
    ) -> tuple[dict[str, Any], int]:
        argv = [
            "workspace",
            "task",
            action,
            "--output-dir",
            str(output),
            "--id",
            task_id,
            "--root",
            str(checkout),
            "--branch",
            "main",
            "--base",
            base_ref,
            "--owner",
            task_id,
            *(part for name in files for part in ("--allow", name)),
            *(part for resource in resources for part in ("--resource", resource)),
        ]
        if summary:
            argv.append("--summary")
        if proposal is not None:
            argv.extend(("--proposal-sha256", proposal))
        if expected is not None:
            argv.extend(("--expect", expected))
        if command is not None:
            argv.extend(("--command", command, "--exit-code", str(exit_code)))
        result = runner.invoke(unified_cli.cli, argv, standalone_mode=False)
        assert result.exception is None, result.exception
        try:
            payload = json.loads(result.output)
            print(json.dumps({"argv": argv, "exit": result.return_value, "result": payload}))
            return payload, result.return_value
        except json.JSONDecodeError as exc:
            raise AssertionError(result.output) from exc

    def success(
        action: str,
        task_id: str,
        files: tuple[str, ...],
        status: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        payload, code = invoke(action, task_id, files, **kwargs)
        assert code == 0 and payload["status"] == status, payload
        return payload

    def refuse(
        action: str,
        task_id: str,
        files: tuple[str, ...],
        reason: str,
        *,
        expected: str | None = None,
        base_ref: str = base,
        resources: tuple[str, ...] = (),
        checkout: Path = root,
        proposal: str | None = None,
    ) -> dict[str, Any]:
        protected = {root, checkout}
        before = {path: (_tree_state(path), _git_state(path)) for path in protected}
        output_before = _tree_state(output)
        payload, code = invoke(
            action,
            task_id,
            files,
            expected=expected,
            base_ref=base_ref,
            resources=resources,
            checkout=checkout,
            proposal=proposal,
        )
        assert code == 1 and payload["status"] == "refused"
        assert reason.casefold() in payload["reason"].casefold(), payload
        assert payload["root"] == str(checkout)
        if checkout == root:
            assert payload["head"] == before[root][1][0]
        assert {path: (_tree_state(path), _git_state(path)) for path in protected} == before
        assert _tree_state(output) == output_before
        return payload

    refuse("start", "wrong-base", ("alpha.txt",), "base_mismatch", base_ref="0" * 40)

    foreign = (tmp_path / "foreign-repository").resolve()
    foreign.mkdir()
    _commit_fixture(foreign, {"foreign.txt": b"independent fixture\n"})
    refuse("start", "wrong-root", ("alpha.txt",), "resume_attachment_mismatch", checkout=foreign)
    refuse("start", "symlink-scope", ("escape/secret.txt",), "unsafe_assignment_path")
    assert _tree_state(outside) == {}

    alias = tmp_path / "output-alias"
    alias.symlink_to(root, target_is_directory=True)
    destination, output = output, alias
    refuse("start", "aliased", ("alpha.txt",), "output directory")
    output = destination
    first = success("start", "first", ("alpha.txt",), "started", resources=("sqlite",))
    first_record = first["record"]
    assert first_record["assignment"]["base"] == base
    assert first_record["assignment"]["root"] == str(root)
    assert first_record["assignment"]["owner"] == "first"
    assert first_record["assignment"]["files"] == ["alpha.txt"]
    assert first_record["resources"] == ["sqlite"]

    second = success("start", "second", ("beta.txt",), "started", resources=("generator:docs",))
    refuse("start", "overlap", ("alpha.txt",), "path conflict")
    candidate = (
        b"diff --git a/alpha.txt b/alpha.txt\n--- a/alpha.txt\n+++ b/alpha.txt\n"
        b"@@ -1 +1 @@\n-alpha original\n+alternate candidate\n"
    )
    proposed_sha = hashlib.sha256(candidate).hexdigest()
    proposed_path = output / f"overlap-{proposed_sha}.patch"
    proposed_path.write_bytes(candidate)
    refused = refuse("start", "overlap", ("alpha.txt",), "path conflict", proposal=proposed_sha)
    assert refused["proposal"] == {
        "path": str(proposed_path.resolve()),
        "sha256": proposed_sha,
        "author": "overlap",
        "files": ["alpha.txt"],
    }
    assert refused["base"] == refused["head"] == base
    _git(root, "apply", "--check", "-", input_data=proposed_path.read_bytes())
    refuse("start", "overlap", ("beta.txt",), "patch paths differ", proposal=proposed_sha)
    refuse("start", "overlap", ("foreign.txt",), "conflicting start", proposal=proposed_sha)
    proposed_path.write_bytes(candidate + b" ")
    refuse("start", "overlap", ("alpha.txt",), "patch digest", proposal=proposed_sha)
    proposed_path.write_bytes(candidate)
    refuse(
        "start",
        "shared-resource",
        ("foreign.txt",),
        "shared resource",
        resources=("generator:docs",),
    )
    refuse(
        "checkpoint",
        "first",
        ("beta.txt",),
        "changed assignment",
        expected=first["sha256"],
        resources=("sqlite",),
    )

    # Same interpreter and version, different executable path. Fail with a
    # usable local diagnosis even when the replacement passes the doctor.
    alias_bin = tmp_path / "alternative-bin"
    alias_bin.symlink_to(Path(sys.prefix) / "bin", target_is_directory=True)
    with monkeypatch.context() as changed:
        changed.setenv("PATH", f"{alias_bin}:{os.environ['PATH']}")
        refuse(
            "resume",
            "first",
            ("alpha.txt",),
            str(alias_bin / "python"),
            expected=first["sha256"],
            resources=("sqlite",),
        )

    first_path = output / "first.json"
    original_record = first_path.read_bytes()
    first_path.write_bytes(original_record + b" ")
    refuse(
        "resume",
        "first",
        ("alpha.txt",),
        "record digest",
        expected=first["sha256"],
        resources=("sqlite",),
    )
    for field, value in (("next", {"payload": "hidden"}), ("pending", "a" * 513), ("raw", [])):
        injected = json.dumps({**first_record, field: value}).encode()
        first_path.write_bytes(injected)
        refuse(
            "resume",
            "first",
            ("alpha.txt",),
            "unexpected continuation fields" if field == "raw" else "short nonempty text",
            expected=hashlib.sha256(injected).hexdigest(),
            resources=("sqlite",),
        )
    first_path.write_bytes(original_record)

    alpha = root / "alpha.txt"
    alpha.write_text("alpha repaired\n")
    diff_check_exit = _git_diff_check(root)
    checkpoint = success(
        "checkpoint",
        "first",
        ("alpha.txt",),
        "checkpointed",
        expected=first["sha256"],
        resources=("sqlite",),
        command="git diff --check",
        exit_code=diff_check_exit,
    )
    record = checkpoint["record"]
    patch_sha = record["patch_sha256"]
    assert record["changed"] == ["alpha.txt"]
    assert len(patch_sha) == 64
    patch_path = output / f"first-{patch_sha}.patch"
    patch = patch_path.read_bytes()
    assert hashlib.sha256(patch).hexdigest() == patch_sha
    assert record["commands"][-1] == {
        "command": "git diff --check",
        "exit_code": 0,
        "provenance": "consumer_asserted",
    }

    summary, code = invoke(
        "resume",
        "first",
        ("alpha.txt",),
        expected=checkpoint["sha256"],
        resources=("sqlite",),
        summary=True,
    )
    assert code == 0
    fields = summary["data"]
    assert fields["command"] == "git diff --check"
    assert fields["command_exit"] == diff_check_exit
    assert fields["command_provenance"] == "consumer_asserted"
    assert fields["python"] and fields["uv"]
    assert output / fields["record_file"] == first_path
    assert all(type(v) in (int, str) and len(str(v)) <= 512 for v in fields.values())
    assert "assignment" not in fields and "changed" not in fields
    raw = first_path.read_bytes()
    for override in (
        {"output_dir": str(root / "foreign.txt")},
        {"next": {"raw": "PRIVATE"}},
        {"next": "PRIVATE" * 100},
    ):
        injected = json.dumps({**record, **override}).encode()
        first_path.write_bytes(injected)
        refused, code = invoke(
            "resume",
            "first",
            ("alpha.txt",),
            expected=hashlib.sha256(injected).hexdigest(),
            resources=("sqlite",),
            summary=True,
        )
        assert code == 1 and refused["data"] == {}
        assert "PRIVATE" not in str(refused) and str(root) not in str(refused)
        assert first_path.read_bytes() == injected
    first_path.write_bytes(raw)
    refuse(
        "resume",
        "first",
        ("alpha.txt",),
        "base_mismatch",
        expected=checkpoint["sha256"],
        base_ref="1" * 40,
        resources=("sqlite",),
    )
    destination, output = output, alias
    refuse(
        "resume",
        "first",
        ("alpha.txt",),
        "output directory",
        expected=checkpoint["sha256"],
        resources=("sqlite",),
    )
    output = destination
    patch_path.write_bytes(patch + b"\n# altered after checkpoint\n")
    refuse(
        "resume",
        "first",
        ("alpha.txt",),
        "patch digest mismatch",
        expected=checkpoint["sha256"],
        resources=("sqlite",),
    )
    patch_path.write_bytes(patch)

    alpha.write_bytes(b"someone else's edit\n")
    refuse(
        "resume",
        "first",
        ("alpha.txt",),
        "working changes differ",
        expected=checkpoint["sha256"],
        resources=("sqlite",),
    )
    alpha.write_bytes(originals["alpha.txt"])
    before = (_tree_state(root), _tree_state(output))
    resumed = success(
        "resume",
        "first",
        ("alpha.txt",),
        "resumed",
        expected=checkpoint["sha256"],
        resources=("sqlite",),
    )
    assert resumed["recovery"] == "coordinator_apply_required"
    assert (_tree_state(root), _tree_state(output)) == before
    _git(root, "apply", "--check", "--binary", "-", input_data=patch)
    _git(root, "apply", "--binary", "-", input_data=patch)
    assert alpha.read_text() == "alpha repaired\n"
    resumed = success(
        "resume",
        "first",
        ("alpha.txt",),
        "resumed",
        expected=checkpoint["sha256"],
        resources=("sqlite",),
    )
    assert resumed["recovery"] == "in_place"
    success(
        "finish",
        "first",
        ("alpha.txt",),
        "finished",
        expected=checkpoint["sha256"],
        resources=("sqlite",),
    )

    beta = root / "beta.txt"
    beta.write_text("beta repaired\n")
    second_diff_check_exit = _git_diff_check(root)
    second_checkpoint = success(
        "checkpoint",
        "second",
        ("beta.txt",),
        "checkpointed",
        expected=second["sha256"],
        resources=("generator:docs",),
        command="git diff --check",
        exit_code=second_diff_check_exit,
    )
    assert second_checkpoint["record"]["changed"] == ["beta.txt"]
    success(
        "finish",
        "second",
        ("beta.txt",),
        "finished",
        expected=second_checkpoint["sha256"],
        resources=("generator:docs",),
    )

    new_start = success(
        "start", "new-file", ("new.txt",), "started", resources=("temporary-files",)
    )
    new_file = root / "new.txt"
    new_file.write_text("created within the assigned scope\n")
    new_checkpoint = success(
        "checkpoint",
        "new-file",
        ("new.txt",),
        "checkpointed",
        expected=new_start["sha256"],
        resources=("temporary-files",),
    )
    assert new_checkpoint["record"]["changed"] == ["new.txt"]
    new_patch_path = output / f"new-file-{new_checkpoint['record']['patch_sha256']}.patch"
    new_patch = new_patch_path.read_bytes()
    assert new_patch_path.parent == output
    new_file.rename(tmp_path / "saved-new.txt")
    _git(root, "apply", "--check", "--binary", "-", input_data=new_patch)
    _git(root, "apply", "--binary", "-", input_data=new_patch)
    assert new_file.read_text() == "created within the assigned scope\n"
    success(
        "finish",
        "new-file",
        ("new.txt",),
        "finished",
        expected=new_checkpoint["sha256"],
        resources=("temporary-files",),
    )

    drift = success("start", "head-drift", ("empty.txt",), "started")
    _git(
        root,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "advance HEAD without changing assignment labels",
    )
    refuse(
        "checkpoint",
        "head-drift",
        ("empty.txt",),
        "base_mismatch",
        expected=drift["sha256"],
    )
    print(json.dumps({"final": _tree_state(root), "handoffs": _tree_state(output)}))
    assert not (tmp_path / "cli-timing.jsonl").exists()
    assert _tree_state(moved_stale) == stale_state
    assert _tree_state(root) == {
        "alpha.txt": ("file", hashlib.sha256(b"alpha repaired\n").hexdigest()),
        "beta.txt": ("file", hashlib.sha256(b"beta repaired\n").hexdigest()),
        "new.txt": ("file", hashlib.sha256(new_file.read_bytes()).hexdigest()),
        "foreign.txt": ("file", hashlib.sha256(foreign_bytes).hexdigest()),
        ".venv": ("symlink", sys.prefix),
        "escape": ("symlink", str(outside)),
    }
