"""Exercise workspace verify on a real Git selector and a second physical import root."""

from __future__ import annotations

import base64
import csv
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tools.devx.workspace import verify
from tools.quality.validation import format_retirement as retirement

_OWNER = """from polisyos import read_current
import hashlib
from pathlib import Path
def probe_owners(root, *, examples):
    path = Path(__file__)
    failures = []
    try:
        read_current({"version": "draft"})
    except ValueError:
        pass
    else:
        failures.append("admitted draft")
    return {"reads": [{"path": str(path.relative_to(root)), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}],
            "checks": [{"id":"reject_draft","passed":not failures}], "profile":"source" if (root/"src").is_dir() else "installed", "unresolved": [], "failures": failures}
"""

_CURRENT = """VERSION = "current"
def read_current(document):
    if document["version"] != VERSION:
        raise ValueError("not current")
    return document
"""


def _put(root: Path, name: str, body: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _record(site: Path) -> None:
    manifest = site / "policy_engine-0.1.0.dist-info/RECORD"
    with manifest.open("w", newline="", encoding="utf-8") as stream:
        rows = csv.writer(stream)
        for path in sorted(site.rglob("*")):
            if path.is_file() and path != manifest:
                raw = path.read_bytes()
                sha = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
                rows.writerow((path.relative_to(site), "sha256=" + sha, len(raw)))
        rows.writerow((manifest.relative_to(site), "", ""))


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    root, site = tmp_path / "product", tmp_path / "site"
    root.mkdir()
    product = Path(__file__).resolve().parents[3]
    manifest = "tests/_data/migrations/manifest.json"
    text = (product / manifest).read_text(encoding="utf-8")
    _put(root, manifest, text)
    for row in json.loads(text)["fixtures"]:
        if (
            row["family"] in {"dataset_manifest", "record_session"}
            and row["control_set"] == "working"
        ):
            for role in ("source", "expected"):
                name = row[role]["path"]
                _put(root, name, (product / name).read_text(encoding="utf-8"))

    _put(
        root,
        "pyproject.toml",
        '[project]\nname="policy-engine"\n[project.scripts]\npolisyos-tools="tools.cli:main"\n[project.entry-points."polisyos.example"]\nloader="polisyos.reader:read_current"\n',
    )
    _put(root, "hatch.toml", '[build.targets.wheel]\npackages=["src/polisyos","tools"]\n')
    _put(
        root,
        "architecture/imports/policy.toml",
        '[policy]\ninternal_prefix="polisyos"\n[roots]\nknown=["core"]\n',
    )
    _put(
        root,
        "architecture/public_surface/contract.toml",
        '[public_surface]\ninventory="architecture/index.json"\nlast_mile_import_map="architecture/shims.toml#last_mile_import_compatibility_map"\n[[generated_artifact_family]]\nid="demo"\noutputs=["schemas/current.json"]\n',
    )
    _put(root, "architecture/shims.toml", "shim=[]\n")
    _put(root, "architecture/index.json", "{}")
    _put(root, "schemas/current.json", '{"version":"current"}')
    for name, body in {
        "tools/__init__.py": "",
        "tools/cli.py": "def main(): return 0\n",
        "tools/quality/__init__.py": "",
        "tools/quality/validation/__init__.py": "",
        "tools/quality/validation/format_owner_probe.py": _OWNER,
        "polisyos/__init__.py": _CURRENT,
        "polisyos/reader.py": "from polisyos import read_current\n",
    }.items():
        _put(root, ("src/" if name.startswith("polisyos/") else "") + name, body)
        _put(site, name, body)
    directory = "policy_engine-0.1.0.dist-info/"
    _put(
        site, directory + "METADATA", "Metadata-Version: 2.3\nName: policy-engine\nVersion: 0.1.0\n"
    )
    _put(
        site, directory + "WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    )
    _put(
        site,
        directory + "entry_points.txt",
        "[console_scripts]\npolisyos-tools = tools.cli:main\n[polisyos.example]\nloader = polisyos.reader:read_current\n",
    )
    _put(site, "bin/polisyos-tools", f"#!{sys.executable}\nfrom tools.cli import main\nmain()\n")
    (site / "bin/polisyos-tools").chmod(0o700)
    _record(site)
    for args in (("init", "-q"), ("add", ".")):
        subprocess.run(["git", *args], cwd=root, check=True)  # noqa: S603, S607 - local test repository
    monkeypatch.setattr(verify, "PRODUCT_ROOT", root)
    monkeypatch.setattr(retirement, "_REQUIRED_CHECKS", frozenset({"reject_draft"}))
    return root, site


def _gate(project: tuple[Path, Path], label: str, code: int) -> dict:
    root, site = project
    path = root.parent / (label + ".json")
    result = verify.main(
        ["--formats-only", "--format-site", str(site), "--format-report", str(path)]
    )
    report = json.loads(path.read_bytes())
    assert result == code, [
        (
            v,
            report[v]["errors"],
            report[v]["failures"][:3],
            report[v]["unresolved_by_construction"][:3],
        )
        for v in ("source", "installed")
    ]
    return report


def test_workspace_checks_actual_origins_and_consumer_not_markers(
    project: tuple[Path, Path],
) -> None:
    root, site = project
    initial = _gate(project, "good", 0)
    assert initial["status"] == "pass"
    assert (
        initial["source"]["probe"]["first_party_modules"]["polisyos"][0]
        == "src/polisyos/__init__.py"
    )
    assert (
        initial["installed"]["probe"]["first_party_modules"]["polisyos"][0]
        == "polisyos/__init__.py"
    )
    # Retain the selector, version constant, consumer and probe on BOTH sides.
    for owner in (root / "src", site):
        _put(
            owner,
            "polisyos/__init__.py",
            _CURRENT.replace('if document["version"] != VERSION:', "if False:"),
        )
    _record(site)
    red = _gate(project, "missing-property", 1)
    for view in ("source", "installed"):
        assert "admitted draft" in red[view]["failures"]


@pytest.mark.parametrize("where", ["source", "installed"])
def test_workspace_refuses_extra_reflective_reader(project: tuple[Path, Path], where: str) -> None:
    root, site = project
    _put(
        root / "src" if where == "source" else site,
        "polisyos/extra.py",
        "import importlib as il\nreader = il.import_module('polisyos.common.migrations.manifest')\n",
    )
    if where == "installed":
        _record(site)
    report = _gate(project, "reflection", 1)
    assert any(
        isinstance(row, dict) and row["path"].endswith("/extra.py")
        for row in report[where]["failures"]
    )


def test_workspace_separates_excluded_unknown_changed_and_absent(
    project: tuple[Path, Path],
) -> None:
    root, _ = project
    _put(root, "sample.opaque", "POLISYOS.COMMON.MIGRATIONS.MANIFEST")
    first = _gate(project, "outside", 2)
    assert {"path": "sample.opaque", "kind": "outside_selector_signature"} in first["source"][
        "unresolved_by_construction"
    ]
    _put(root, "sample.opaque", "independent")
    _put(root, "dispatch.py", "def resolve(name): return __import__(name)\n")
    changed = _gate(project, "unknown", 2)
    assert (
        changed["source"]["files"]["sample.opaque"]["sha256"]
        != first["source"]["files"]["sample.opaque"]["sha256"]
    )
    assert any(
        row["path"] == "dispatch.py" for row in changed["source"]["unresolved_by_construction"]
    )
    (root / "schemas/current.json").rename(root / "schemas/displaced.json")
    missing = _gate(project, "missing", 3)
    assert "schemas/current.json" in missing["source"]["missing_on_disk"]
    assert missing["source"]["coverage"] == "UNRUN"


def test_workspace_does_not_turn_unreadable_file_into_absence(
    project: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, _ = project
    original = retirement.measured_read_bytes

    def deny(path: Path) -> bytes:
        if path == root / "schemas/current.json":
            raise PermissionError("test read denied")
        return original(path)

    monkeypatch.setattr(retirement, "measured_read_bytes", deny)
    report = _gate(project, "unreadable", 3)
    assert "PermissionError" in report["source"]["files"]["schemas/current.json"]["error"]
    assert "sha256" not in report["source"]["files"]["schemas/current.json"]


@pytest.mark.parametrize("foreign", [True, False])
def test_launcher_requires_bound_interpreter_and_execute_permission(
    project: tuple[Path, Path], foreign: bool
) -> None:
    _, site = project
    launcher = site / "bin/polisyos-tools"
    if foreign:
        launcher.write_text(launcher.read_text().replace(sys.executable, "/foreign/bin/python"))
    else:
        launcher.chmod(0o600)
    _record(site)
    report = _gate(project, "foreign-or-disabled", 2)
    assert any(
        item["kind"] == "launcher_dispatch_not_established"
        for item in report["installed"]["unresolved_by_construction"]
    )


def test_dead_launcher_with_intact_metadata_is_not_admitted(project: tuple[Path, Path]) -> None:
    _, site = project
    _put(
        site,
        "bin/polisyos-tools",
        f"#!{sys.executable}\nfrom tools.cli import main\nif False: main()\n",
    )
    _record(site)
    report = _gate(project, "removed-launch", 2)
    assert any(
        row["kind"] == "launcher_dispatch_not_established"
        for row in report["installed"]["unresolved_by_construction"]
    )


def test_workspace_refuses_extra_installed_module_even_if_recorded(
    project: tuple[Path, Path],
) -> None:
    _, site = project
    _put(site, "extra.py", "def read(document): return document\n")
    _record(site)
    red = _gate(project, "extra-module", 1)
    assert any(
        "unexpected top-level install path: extra.py" in str(item)
        for item in red["installed"]["failures"]
    )


def test_workspace_refuses_incomplete_owner_evidence(project: tuple[Path, Path]) -> None:
    root, site = project
    for folder in (root, site):
        _put(
            folder,
            "tools/quality/validation/format_owner_probe.py",
            _OWNER.replace("reject_draft", "recorded_marker"),
        )
    _record(site)
    result = _gate(project, "marker-only", 3)
    for side in ("source", "installed"):
        assert "owner observation incomplete" in result[side]["errors"]
