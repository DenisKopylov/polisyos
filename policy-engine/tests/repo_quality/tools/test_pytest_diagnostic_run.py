"""Independent diagnostic attempts retain failed, absent and incomplete phases."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tools.quality.testing.pytest_diagnostic_run import replay_attempt, run_attempt


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Confine actual pytest children to a tiny source and output pair."""
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    root = tmp_path / "source"
    (root / "tests").mkdir(parents=True)
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    return root


def _run(root: Path, name: str, *files: str, **options: Any) -> dict[str, Any]:
    if not (root / ".git").exists():
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(["git", "-C", str(root), "add", "tests", "pytest.ini"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-qm",
                "selected sources",
            ],
            check=True,
        )
    return run_attempt(
        cwd=root,
        directory=root.parent / name,
        selectors=files,
        profile="test",
        job="local",
        max_rss_bytes=1024**3,
        disk_floor_bytes=0,
        wall_seconds=options.pop("wall_seconds", 20),
        **options,
    )


def test_dynamic_collection_and_changed_file_are_not_one_denominator(workspace: Path) -> None:
    source = workspace / "tests/test_dynamic.py"
    source.write_text(
        "import pytest\n@pytest.mark.parametrize('n',[1,2],ids=['one','two::inner'])\n"
        "def test_number(n): assert n\n",
        encoding="utf-8",
    )
    other = workspace / "tests/test_other.py"
    other.write_text("def test_ok(): pass\n", encoding="utf-8")
    files = ("tests/test_dynamic.py", "tests/test_other.py")
    initial = _run(workspace, "first", *files, collect_only=True)
    reverse = _run(workspace, "reverse", *reversed(files), collect_only=True)
    assert initial["status"] == reverse["status"] == "collected_only"
    assert (
        initial["nodes"]
        == reverse["nodes"]
        == {
            "tests/test_dynamic.py::test_number[one]": "unrun",
            "tests/test_dynamic.py::test_number[two::inner]": "unrun",
            "tests/test_other.py::test_ok": "unrun",
        }
    )
    assert {row["path"] for row in initial["inventory"]} == set(files)
    source.write_text("def test_number(): pass\n", encoding="utf-8")
    with pytest.raises(ValueError):
        replay_attempt(workspace.parent / "first", attempt_id=initial["attempt_id"])
    later = _run(workspace, "later", *files, collect_only=True)
    assert later["nodes"] == {
        "tests/test_dynamic.py::test_number": "unrun",
        "tests/test_other.py::test_ok": "unrun",
    }


def test_ordinary_phase_and_missing_observer_are_not_equivalent(workspace: Path) -> None:
    source = workspace / "tests/test_outcome.py"
    source.write_text(
        "import pytest\n"
        "@pytest.fixture\ndef broken(): raise RuntimeError('setup failed')\n"
        "def test_bad_fixture(broken): pass\n"
        "def test_ok(): assert True\n"
        "def test_broken(): assert False\n"
        "def test_skipped(): pytest.skip('no feature')\n"
        "@pytest.mark.skip(reason='platform')\ndef test_platform(): pass\n",
        encoding="utf-8",
    )
    run = _run(workspace, "mixed", "tests/test_outcome.py")
    assert run["status"] == "mixed", run["problems"]
    assert run["exit"] == 1
    assert {name.split("::")[-1]: state for name, state in run["nodes"].items()} == {
        "test_bad_fixture": "setup_error",
        "test_ok": "passed",
        "test_broken": "call_failed",
        "test_skipped": "call_skipped",
        "test_platform": "setup_skipped",
    }
    directory = workspace.parent / "mixed"
    assert replay_attempt(directory, attempt_id=run["attempt_id"]) == run
    with pytest.raises(ValueError, match="foreign attempt"):
        replay_attempt(directory, attempt_id="other")
    phase = directory / "phases.json"
    phase.rename(directory / "withheld-phases.json")
    report = replay_attempt(directory, attempt_id=run["attempt_id"])
    assert (directory / "junit.xml").stat().st_size > 0
    assert report["status"] == "incomplete_observation"
    assert "missing:phases.json" in report["problems"]
    assert set(report["nodes"].values()) == {"unrun"}


def test_no_nodes_import_error_and_missing_junit(workspace: Path) -> None:
    name = "tests/test_empty.py"
    file = workspace / name
    file.write_text("# no tests\n", encoding="utf-8")
    assert _run(workspace, "empty", name)["status"] == "no_selected_nodes"
    file.write_text("import intentionally_unavailable_diagnostic_dependency\n", encoding="utf-8")
    failed = _run(workspace, "collection-error", name)
    assert failed["status"] == "collection_error", failed["problems"]
    file.write_text("def test_visible(): pass\n", encoding="utf-8")
    run = _run(workspace, "valid", name)
    assert run["status"] == "passed"
    directory = workspace.parent / "valid"
    xml = directory / "junit.xml"
    xml.write_bytes(xml.read_bytes().replace(b"test_visible", b"test_swapped"))
    assert (
        replay_attempt(directory, attempt_id=run["attempt_id"])["status"]
        == "incomplete_observation"
    )
    # Even a matching new byte hash must not make this a valid property.
    import hashlib

    receipt = json.loads((directory / "receipt.json").read_bytes())
    receipt["evidence"]["junit.xml"] = "sha256:" + hashlib.sha256(xml.read_bytes()).hexdigest()
    (directory / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    replay = replay_attempt(directory, attempt_id=run["attempt_id"])
    assert "junit_mismatch" in replay["problems"] and replay["status"] == "incomplete_observation"


def test_stop_before_next_body_preserves_selection(workspace: Path) -> None:
    name = "tests/test_stopped.py"
    (workspace / name).write_text(
        "import os\ndef test_stop(): os._exit(7)\ndef test_later(): pass\n", encoding="utf-8"
    )
    run = _run(workspace, "stopped", name)
    assert run["exit"] == 7 and run["status"] == "incomplete_observation"
    assert run["nodes"] == {name + "::test_stop": "unrun", name + "::test_later": "unrun"}
    assert "missing:phases.json" in run["problems"]


def test_module_skip_and_node_selection_are_reconciled(workspace: Path) -> None:
    good = "tests/test_run.py"
    missing = "tests/test_missing.py"
    (workspace / good).write_text("def test_a(): pass\ndef test_b(): pass\n", encoding="utf-8")
    (workspace / missing).write_text(
        "import pytest\npytest.skip('input absent', allow_module_level=True)\n", encoding="utf-8"
    )
    mixed = _run(workspace, "module-skip", good, missing)
    assert mixed["exit"] == 0 and mixed["status"] == "incomplete_observation"
    assert "collection_skipped" in mixed["problems"]
    (workspace / missing).write_text("# no matching test functions\n", encoding="utf-8")
    partial = _run(workspace, "partly-empty", good, missing)
    assert partial["exit"] == 0 and partial["status"] == "mixed"
    assert partial["empty_selected_files"] == [missing]
    assert partial["unrun_reason"] == "empty_selected_files"
    scoped = _run(workspace, "scoped", good + "::test_a")
    assert scoped["status"] == "passed" and scoped["nodes"] == {good + "::test_a": "passed"}
    excluded = _run(workspace, "filtered", good, deselect=[good + "::test_b"])
    assert excluded["status"] == "passed" and excluded["nodes"] == scoped["nodes"]
    assert excluded["inventory"][0]["deselected_node_ids"] == [good + "::test_b"]


def test_unrequested_item_cannot_make_the_attempt_pass(workspace: Path) -> None:
    source = "tests/test_changed_selection.py"
    (workspace / source).write_text("def test_a(): pass\n", encoding="utf-8")
    (workspace / "conftest.py").write_text(
        "def pytest_collection_modifyitems(items):\n"
        "    items[0]._nodeid = 'tests/test_outside.py::test_other'\n",
        encoding="utf-8",
    )
    replaced = _run(workspace, "replacement", source + "::test_a")
    assert replaced["exit"] == 0 and replaced["status"] == "incomplete_observation"
    assert "outside_requested_nodes" in replaced["problems"]
    assert "missing_requested_nodes" in replaced["problems"]
    assert "inventory_integrity" in replaced["problems"]


def test_candidate_batches_cover_pinned_files_once_and_reject_dirty_sources(
    workspace: Path,
) -> None:
    names = [f"tests/test_file_{number:02}.py" for number in range(17)]
    for name in names:
        (workspace / name).write_text("def test_value(): pass\n", encoding="utf-8")
    _run(workspace, "anchor", names[0], collect_only=True)
    head = subprocess.check_output(
        ["git", "-C", str(workspace), "rev-parse", "HEAD"], text=True
    ).strip()
    one = _run(workspace, "one", candidate_batch=1, at_commit=head, collect_only=True)
    two = _run(workspace, "two", candidate_batch=2, at_commit=head, collect_only=True)
    assert one["status"] == two["status"] == "collected_only"
    assert one["selected"] + two["selected"] == names
    assert one["candidate_scope"]["batches"] == 2
    assert one["candidate_scope"]["paths_sha256"] == two["candidate_scope"]["paths_sha256"]
    with pytest.raises(ValueError, match="pinned commit"):
        _run(workspace, "foreign", candidate_batch=1, at_commit="0" * 40, collect_only=True)
    (workspace / names[-1]).write_text("def test_other(): pass\n", encoding="utf-8")
    with pytest.raises(ValueError, match="pinned commit"):
        _run(workspace, "changed", candidate_batch=2, at_commit=head, collect_only=True)


def test_junit_counts_teardown_error_events_separately(workspace: Path) -> None:
    """Check both inverse pytest XML layouts against the observed phases."""
    name = "tests/test_after.py"
    (workspace / name).write_text(
        "import pytest\n@pytest.fixture\ndef after():\n"
        "    yield\n    raise RuntimeError('after')\n"
        "def test_body_pass(after): pass\n"
        "def test_body_skip(after): pytest.skip('unavailable')\n"
        "def test_body_fail(after): assert False\n",
        encoding="utf-8",
    )
    for label, node, status in [
        ("after-pass", "test_body_pass", "teardown_error"),
        ("after-skip", "test_body_skip", "teardown_error"),
        ("after-fail", "test_body_fail", "call_failed_and_teardown_error"),
    ]:
        selector = name + "::" + node
        report = _run(workspace, label, selector)
        assert report["status"] == status, report["problems"]
        assert report["nodes"] == {selector: status}
        assert report["exit"] == 1


def test_required_profile_refuses_all_dependents_before_collecting(workspace: Path) -> None:
    """One absent or unusable input blocks only this selection, before module import."""
    test = "tests/test_dependent.py"
    (workspace / test).write_text(
        "from pathlib import Path\nPath('launched').touch()\n"
        "def test_one(): pass\ndef test_two(): pass\n",
        encoding="utf-8",
    )
    profile = workspace.parent / "production_data"
    profile.mkdir()
    selection = [test + "::test_one", test + "::test_two"]
    for name, content, reason in [
        ("absent", None, "manifest_missing"),
        ("broken", b"{", "manifest_invalid_json"),
        ("wrong", b'{"schema_version":"0"}', "manifest_invalid_schema"),
    ]:
        if content is not None:
            (profile / "manifest.json").write_bytes(content)
        result = _run(
            workspace,
            name,
            *selection,
            production_root=profile,
            dataset_version="datasets-v1",
            dataset_id="fixture-dataset",
        )
        assert result["status"] == "unrun" and result["unrun_reason"] == reason
        assert result["unrun_selectors"] == selection and result["nodes"] == {}
        assert result["exit"] is None and not (workspace / "launched").exists()
        assert not (workspace.parent / name / "process").exists()
        assert replay_attempt(workspace.parent / name, attempt_id=result["attempt_id"]) == result
    old = workspace.parent / "absent"
    with pytest.raises(ValueError, match="changed preflight input"):
        replay_attempt(
            old, attempt_id=json.loads((old / "attempt.json").read_bytes())["attempt_id"]
        )
    independent = _run(workspace, "independent", selection[0])
    assert independent["status"] == "passed" and (workspace / "launched").is_file()


def test_ready_profile_reaches_the_selected_child_and_cannot_be_reused(workspace: Path) -> None:
    """The real child resolves the checked dataset, without an ambient fallback."""
    from tests.repo_quality.tools.test_pytest_data_preflight import build_native_data_profile_root

    root = workspace.parent / "production_data"
    build_native_data_profile_root(root)
    test = "tests/test_selected_data.py"
    (workspace / test).write_text(
        "from pathlib import Path\nimport os\ndef test_actual_root():\n"
        "    root=Path(os.environ['POLISYOS_PRODUCTION_DATA_ROOT'])\n"
        "    assert root==Path.cwd().parent/'production_data'\n"
        "    assert (root/'manifest.json').is_file()\n",
        encoding="utf-8",
    )
    alias = workspace.parent / "alias"
    alias.symlink_to(root, target_is_directory=True)
    refused = _run(
        workspace,
        "redirectable",
        test,
        production_root=alias,
        dataset_version="datasets-v1",
        dataset_id="fixture-dataset",
    )
    assert refused["status"] == "unrun" and refused["unrun_reason"] == "root_unavailable"
    assert not (workspace.parent / "redirectable" / "process").exists()
    result = _run(
        workspace,
        "selected",
        test,
        production_root=root,
        dataset_version="datasets-v1",
        dataset_id="fixture-dataset",
    )
    assert result["status"] == "passed", result["problems"]
    directory = workspace.parent / "selected"
    assert replay_attempt(directory, attempt_id=result["attempt_id"]) == result
    missing = root / "manifest.json"
    assert missing.stat().st_nlink == 1
    missing.write_bytes(b"{}")
    with pytest.raises(ValueError, match="changed preflight input"):
        replay_attempt(directory, attempt_id=result["attempt_id"])


def test_unavailable_required_file_is_a_prelaunch_refusal(workspace: Path) -> None:
    test = "tests/test_no_input.py"
    (workspace / test).write_text("raise RuntimeError('must not import')\n", encoding="utf-8")
    missing = Path("needed.json")
    report = _run(workspace, "no-input", test, inputs=[missing])
    assert report["status"] == "unrun" and report["unrun_reason"] == "required_input_unavailable"
    assert not (workspace.parent / "no-input" / "process").exists()
    (workspace / missing).write_text("{}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="changed preflight input"):
        replay_attempt(workspace.parent / "no-input", attempt_id=report["attempt_id"])
