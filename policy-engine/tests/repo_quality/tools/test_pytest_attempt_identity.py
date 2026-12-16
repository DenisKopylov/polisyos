from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from tools.quality.testing import pytest_attempt_identity as identity


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"),
    )


def _workspace(root: Path) -> Path:
    selected = root / "tests" / "test_sample.py"
    selected.parent.mkdir(parents=True)
    selected.write_text("def test_example():\n    assert 1 == 1\n", encoding="utf-8")
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    (root / "tests" / "conftest.py").write_text(
        "def sample_fixture(): return 1\n", encoding="utf-8"
    )
    (root / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    required = root / "data" / "manifest.json"
    required.parent.mkdir()
    required.write_text('{"schema":"v1"}\n', encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "identity-test@example.invalid")
    _git(root, "config", "user.name", "Identity Test")
    _git(
        root,
        "add",
        "tests/test_sample.py",
        "pytest.ini",
        "pyproject.toml",
        "tests/conftest.py",
        "uv.lock",
        "data/manifest.json",
    )
    _git(root, "commit", "-qm", "fixture")
    return required


def _plugin_session(config_path: Path, plugin_path: Path) -> SimpleNamespace:
    module = ModuleType("sample_observer")
    module.__file__ = str(plugin_path)
    module.__loader__ = None
    config = SimpleNamespace(
        inipath=config_path,
        rootpath=config_path.parent,
        invocation_params=SimpleNamespace(args=("tests/test_sample.py", "--token", "private")),
        pluginmanager=SimpleNamespace(list_name_plugin=lambda: [("sample-observer", module)]),
    )
    return SimpleNamespace(config=config)


def test_parent_identity_binds_selected_files_inputs_and_harness_files(tmp_path: Path) -> None:
    required = _workspace(tmp_path)
    parent = identity.parent_identity(
        cwd=tmp_path, selected=("tests/test_sample.py",), inputs=(required,)
    )

    assert parent["repository"]["status"] == "bound"
    assert parent["readiness"]["selected_sources"] == "bound"
    assert parent["readiness"]["required_inputs"] == "bound"
    assert {row["role"] for row in parent["measured_files"] if row["status"] == "read"} >= {
        "config_candidate",
        "lock_candidate",
    }
    assert parent["selected"][0]["sha256"].startswith("sha256:")
    assert parent["selected"][0]["git_status"] == "clean"


@pytest.mark.parametrize(
    ("relative", "field"),
    [
        ("tests/test_sample.py", "selected"),
        ("pytest.ini", "measured_files"),
        ("tests/conftest.py", "measured_files"),
        ("uv.lock", "measured_files"),
        ("data/manifest.json", "inputs"),
    ],
)
def test_verify_identity_rejects_same_path_with_changed_bytes(
    tmp_path: Path, relative: str, field: str
) -> None:
    required = _workspace(tmp_path)
    parent = identity.parent_identity(
        cwd=tmp_path, selected=("tests/test_sample.py",), inputs=(required,)
    )
    plugin = tmp_path / "observer.py"
    plugin.write_text("PLUGIN = 1\n", encoding="utf-8")
    child = identity.child_identity(_plugin_session(tmp_path / "pytest.ini", plugin))

    target = tmp_path / relative
    before_row = next(row for row in parent[field] if row["path"] == str(target))
    target.write_text(target.read_text(encoding="utf-8") + "# changed\n", encoding="utf-8")
    updated = identity.parent_identity(
        cwd=tmp_path, selected=("tests/test_sample.py",), inputs=(required,)
    )
    after_row = next(row for row in updated[field] if row["path"] == str(target))
    assert before_row["sha256"] != after_row["sha256"]
    with pytest.raises(ValueError, match="identity changed"):
        identity.verify_identity(cwd=tmp_path, parent=parent, child=child)


def test_unrelated_working_tree_change_does_not_invalidate_selected_attempt(tmp_path: Path) -> None:
    required = _workspace(tmp_path)
    parent = identity.parent_identity(
        cwd=tmp_path, selected=("tests/test_sample.py",), inputs=(required,)
    )
    plugin = tmp_path / "observer.py"
    plugin.write_text("PLUGIN = 1\n", encoding="utf-8")
    child = identity.child_identity(_plugin_session(tmp_path / "pytest.ini", plugin))
    (tmp_path / "unselected.py").write_text("changed = True\n", encoding="utf-8")

    identity.verify_identity(cwd=tmp_path, parent=parent, child=child)


def test_child_identity_binds_config_plugin_and_redacts_secret_arguments(tmp_path: Path) -> None:
    config = tmp_path / "pytest.ini"
    config.write_text("[pytest]\n", encoding="utf-8")
    plugin = tmp_path / "observer.py"
    plugin.write_text("PLUGIN = 1\n", encoding="utf-8")
    session = _plugin_session(config, plugin)
    child = identity.child_identity(session)

    assert child["readiness"]["active_config"] == "bound"
    assert child["readiness"]["plugin_sources"] == "bound"
    assert child["pytest"]["argv"] == ["tests/test_sample.py", "--token", "<redacted>"]
    assert child["pytest"]["argv_status"] == "redacted"

    plugin.write_text("PLUGIN = 2\n", encoding="utf-8")
    parent = identity.parent_identity(cwd=tmp_path, selected=(), inputs=())
    with pytest.raises(ValueError, match="pytest plugin file identity changed"):
        identity.verify_identity(cwd=tmp_path, parent=parent, child=child)


def test_missing_required_sources_are_typed_as_blocking_unknowns(tmp_path: Path) -> None:
    selected = tmp_path / "tests" / "test_sample.py"
    selected.parent.mkdir()
    selected.write_text("def test_example():\n    pass\n", encoding="utf-8")
    parent = identity.parent_identity(
        cwd=tmp_path,
        selected=("tests/test_sample.py", "tests/missing.py"),
        inputs=(tmp_path / "data" / "missing.json",),
    )

    assert parent["readiness"]["selected_sources"] == "incomplete"
    assert parent["readiness"]["required_inputs"] == "incomplete"
    assert {row["surface"] for row in parent["blocking_unknowns"]} >= {
        "selected_source",
        "required_input",
        "repository_revision",
    }


def test_no_git_checkout_keeps_content_identity_and_names_revision_unknown(tmp_path: Path) -> None:
    selected = tmp_path / "test_sample.py"
    selected.write_text("def test_example():\n    pass\n", encoding="utf-8")
    parent = identity.parent_identity(cwd=tmp_path, selected=("test_sample.py",), inputs=())

    assert parent["selected"][0]["status"] == "read"
    assert parent["repository"]["status"] == "not_established"
    assert any(row["surface"] == "repository_revision" for row in parent["blocking_unknowns"])


def test_distribution_version_change_changes_child_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = tmp_path / "pytest.ini"
    config.write_text("[pytest]\n", encoding="utf-8")
    plugin = tmp_path / "observer.py"
    plugin.write_text("PLUGIN = 1\n", encoding="utf-8")
    session = _plugin_session(config, plugin)

    class Distribution:
        def __init__(self, version: str) -> None:
            self.metadata = {"Name": "fixture-dependency"}
            self.version = version

        def locate_file(self, value: str) -> Path:
            return tmp_path

    version = "1.0"
    monkeypatch.setattr(identity.metadata, "distributions", lambda: [Distribution(version)])
    before = identity.child_identity(session)
    version = "2.0"
    after = identity.child_identity(session)

    assert before["runtime"]["distributions"]["entries"][0]["version"] == "1.0"
    assert after["runtime"]["distributions"]["entries"][0]["version"] == "2.0"
    assert before["identity_sha256"] != after["identity_sha256"]


def test_identity_digest_rejects_changed_receipt_fields(tmp_path: Path) -> None:
    selected = tmp_path / "test.py"
    selected.write_text("def test_ok(): pass\n", encoding="utf-8")
    parent = identity.parent_identity(cwd=tmp_path, selected=("test.py",), inputs=())
    plugin = tmp_path / "observer.py"
    plugin.write_text("PLUGIN = 1\n", encoding="utf-8")
    child = identity.child_identity(_plugin_session(tmp_path / "pytest.ini", plugin))
    changed = dict(parent, selected_paths=["other.py"])

    with pytest.raises(ValueError, match="digest"):
        identity.verify_identity(cwd=tmp_path, parent=changed, child=child)
