"""Prove native Hatch discovery with real repository packages and backend artifacts."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import shlex
import shutil
import subprocess
import tarfile
import tomllib
import zipfile
from pathlib import Path

import pytest
from hatchling.builders.sdist import SdistBuilder
from hatchling.builders.wheel import WheelBuilder

ROOT = Path(__file__).resolve().parents[3]
# Original build contract, retained as an independent migration control.
LEGACY = """[tool.hatch.build.targets.wheel]
packages = ["src/polisyos", "tools"]

[tool.hatch.build]
directory = "_build/dist"

[tool.hatch.build.targets.sdist]
include = [
  "src/polisyos",
  "benchmarks",
  "docs",
  "ops",
  "schemas",
  "tools",
  "CHANGELOG.md",
  "README.md",
  "ruff.toml",
  "mypy.ini",
  "basedpyright.toml",
  "pytest.ini",
  "mutmut.cfg",
  "pyproject.toml",
]
"""
INCLUDES = tomllib.loads(LEGACY)["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]
# Two governance documents are outside this lane's permitted content denominator.
EXCLUDED_NAMES = {"debt-register.md", "ledger.md"}
HANDOFF_ROOT = "docs/research/e02-cloud-test-plan/implementation-handoffs/"
CHECKOUT_ONLY_ROOTS = (
    "docs/plans/active/agent-packages/PolicyOS_E02R2/",
    "docs/plans/active/agent-packages/PolicyOS_E02_Combined_Agent_Package/parent/",
    "docs/plans/active/atlas-slices/receipts/ds6-c13-raw/",
    "docs/research/PolicyOS_E02_Executor_Final_v3/",
    HANDOFF_ROOT + "A/orch04-recovery-20261008/",
    *(HANDOFF_ROOT + lane + "/" for lane in ("B", "C", "D", "E", "F", "G")),
    HANDOFF_ROOT + "LOCAL/crosswalk/",
    HANDOFF_ROOT + "LOCAL/executor-continuation-plan-20261027/",
    HANDOFF_ROOT + "LOCAL/reviews/",
    HANDOFF_ROOT + "LOCAL/source-delivery-20261030-r1/",
    "docs/superpowers/journals/gy-eight-gaps-evidence/",
    "docs/superpowers/journals/gy-phase5-evidence/",
    "docs/superpowers/journals/receipts/2026-09-01-debt-p-dashboard-evidence/c13/",
    "docs/superpowers/journals/receipts/2026-09-01-debt-p-dashboard-evidence/c13-final/",
    "docs/superpowers/journals/receipts/2026-09-01-debt-p-dashboard-evidence/c13-passing/",
)
CHECKOUT_ONLY_BUNDLE_INDEX = (
    "docs/plans/active/agent-packages/PolicyOS_E02_Combined_Agent_Package/"
    "PolicyOS_Combined_Remediation_E02_Agent_Bundles.md"
)


def _replace(path: Path, text: str) -> None:
    path.unlink(missing_ok=True)  # Scratch clones share immutable source inodes.
    path.write_text(text)


def _clone(source: Path, destination: Path) -> Path:
    shutil.copytree(
        source, destination, copy_function=os.link, ignore=shutil.ignore_patterns("_build")
    )
    return destination


def _commit_gcp_source_fixture(workspace: Path) -> None:
    """Give the archive test a tiny committed repository for its copied source."""
    subprocess.run(["git", "init", "--quiet", str(workspace)], check=True)
    for key, value in (
        ("user.name", "GCP source archive fixture"),
        ("user.email", "gcp-fixture@example.invalid"),
    ):
        subprocess.run(["git", "-C", str(workspace), "config", key, value], check=True)
    subprocess.run(["git", "-C", str(workspace), "add", "--all", "--", "policy-engine"], check=True)
    subprocess.run(
        ["git", "-C", str(workspace), "commit", "--quiet", "-m", "GCP source archive fixture"],
        check=True,
    )


def _wheel(root: Path) -> tuple[Path, dict[str, str]]:
    wheel = Path(next(WheelBuilder(str(root)).build(versions=["standard"])))
    with zipfile.ZipFile(wheel) as archive:
        content = {
            name: hashlib.sha256(archive.read(name)).hexdigest()
            for name in archive.namelist()
            if not name.endswith("/RECORD")
        }
    return wheel, content


def _sdist(root: Path) -> tuple[Path, dict[str, str]]:
    archive_path = Path(next(SdistBuilder(str(root)).build()))
    with tarfile.open(archive_path) as archive:
        content = {}
        for member in archive.getmembers():
            if member.isfile():
                stream = archive.extractfile(member)
                assert stream is not None
                content[member.name.split("/", 1)[1]] = hashlib.sha256(stream.read()).hexdigest()
    return archive_path, content


def test_sdist_workspace_links_do_not_hide_canonical_members(tmp_path: Path) -> None:
    """An ignored pnpm link must not claim the real package before Hatch visits it."""
    member = "packages/atlas-ui/README.md"
    catalog = "data/dataset_catalog/metrics_map.yaml"
    for name in (
        "pyproject.toml",
        "hatch.toml",
        ".gitignore",
        "LICENSE",
        "README.md",
        member,
        catalog,
    ):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    private = "data/dataset_catalog/docs/local.json"
    (tmp_path / private).parent.mkdir()
    (tmp_path / private).write_text("{}")
    local_notes = "data/dataset_catalog/docs/README.md"
    (tmp_path / local_notes).write_text("Local only")
    _, clean = _sdist(tmp_path)
    assert clean[catalog] == hashlib.sha256((ROOT / catalog).read_bytes()).hexdigest()
    assert private not in clean
    assert local_notes not in clean
    assert clean[member] == hashlib.sha256((ROOT / member).read_bytes()).hexdigest()
    link = tmp_path / "apps/runtime-dashboard/node_modules/@polisyos/atlas-ui"
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp_path / "packages/atlas-ui", target_is_directory=True)
    _, installed = _sdist(tmp_path)
    assert installed == clean


@pytest.fixture(scope="module")
def contexts(tmp_path_factory):
    scratch = tmp_path_factory.mktemp("hatch-contexts")
    native = scratch / "native"
    native.mkdir()
    listed = (
        subprocess.check_output(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
            cwd=ROOT,
        )
        .decode()
        .split("\0")
    )
    force_include_sources = tomllib.loads((ROOT / "hatch.toml").read_text())["build"]["targets"][
        "wheel"
    ]["force-include"]
    source_roots = [*INCLUDES, *force_include_sources, "ruff.generated.toml", "hatch.toml"]
    selected = sorted(
        {
            name
            for name in listed
            if name
            and Path(name).name.casefold() not in EXCLUDED_NAMES
            and any(name == prefix or name.startswith(prefix + "/") for prefix in source_roots)
        }
    )
    copied = []
    for name in selected:
        source = ROOT / name
        assert source.is_file(), f"missing or non-file packaging input: {name}"
        assert not source.is_symlink(), f"unresolved packaging input: {name}"
        destination = native / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        copied.append(name)
    legacy = _clone(native, scratch / "legacy")
    (legacy / "hatch.toml").unlink(missing_ok=True)
    metadata = (native / "pyproject.toml").read_text().split("[tool.hatch.", 1)[0]
    _replace(legacy / "pyproject.toml", metadata + LEGACY)
    print(
        json.dumps(
            {
                "backend": importlib.metadata.version("hatchling"),
                "context_paths": len(copied),
                "excluded_basenames": sorted(EXCLUDED_NAMES),
                "source_packages": ["src/polisyos", "tools"],
            },
            sort_keys=True,
        )
    )
    return native, legacy, scratch


def test_native_backend_preserves_complete_wheel_and_sdist_contract(contexts):
    native, legacy, scratch = contexts
    old_wheel, old_members = _wheel(legacy)
    old_sdist, old_sdist_members = _sdist(legacy)
    assert (native / "hatch.toml").is_file(), "native Hatch configuration is required"
    assert "hatch" not in tomllib.loads((native / "pyproject.toml").read_text()).get("tool", {})
    new_wheel, new_members = _wheel(native)
    new_sdist, new_sdist_members = _sdist(native)
    assert (
        old_wheel.parent.relative_to(legacy)
        == new_wheel.parent.relative_to(native)
        == Path("_build/dist")
    )
    assert (
        old_sdist.parent.relative_to(legacy)
        == new_sdist.parent.relative_to(native)
        == Path("_build/dist")
    )
    force_include = tomllib.loads((native / "hatch.toml").read_text())["build"]["targets"]["wheel"][
        "force-include"
    ]
    force_targets = set(force_include.values())
    assert set(new_members) == set(old_members) | force_targets
    assert {name: new_members[name] for name in old_members} == old_members
    source_hashes = {
        target: hashlib.sha256((native / source).read_bytes()).hexdigest()
        for source, target in force_include.items()
    }
    assert {target: new_members[target] for target in source_hashes} == source_hashes
    assert any(name.startswith("tools/") for name in new_members)
    old_wire = tomllib.loads((legacy / "pyproject.toml").read_text())
    new_wire = tomllib.loads((native / "pyproject.toml").read_text())
    del old_wire["tool"]["hatch"]
    assert old_wire == new_wire  # Also preserves empty extension groups and uv tables.
    force_sources = set(force_include)
    assert "ruff.generated.toml" in new_sdist_members
    assert "ruff.generated.toml" not in old_sdist_members
    assert set(new_sdist_members) - set(old_sdist_members) == (
        force_sources - set(old_sdist_members)
    ) | {"hatch.toml", "ruff.generated.toml"}
    expected_omissions = {
        name
        for name in old_sdist_members
        if name.startswith(CHECKOUT_ONLY_ROOTS)
        or name == CHECKOUT_ONLY_BUNDLE_INDEX
        or (Path(name).parent == Path("docs/archive") and name.endswith(".zip"))
    }
    assert expected_omissions
    assert old_sdist_members.keys() - new_sdist_members.keys() == expected_omissions
    surviving_paths = old_sdist_members.keys() & new_sdist_members.keys()
    assert {
        name for name in surviving_paths if old_sdist_members[name] != new_sdist_members[name]
    } == {"pyproject.toml"}
    assert (
        HANDOFF_ROOT + "LOCAL/q2-packaging/builder-inputs/hatchling-1.27.0-wheel-lock-r1.json"
        in new_sdist_members
    )
    extracted = scratch / "extracted"
    with tarfile.open(new_sdist) as archive:
        archive.extractall(extracted, filter="data")
    (rebuilt_root,) = extracted.iterdir()
    _, rebuilt_members = _wheel(rebuilt_root)
    assert rebuilt_members == new_members
    print(
        json.dumps(
            {
                "wheel_members_except_record": len(new_members),
                "sdist_members": len(new_sdist_members),
                "sdist_delta": sorted(force_sources | {"hatch.toml"}),
            }
        )
    )


def test_historical_openapi_example_is_present_in_native_wheel_and_sdist(contexts):
    native, _legacy, _scratch = contexts
    source = (
        "src/polisyos/runtime/http/_resources/confidence_ledger_risk_spend_openapi_example.json"
    )
    wheel_target = (
        "polisyos/runtime/http/_resources/confidence_ledger_risk_spend_openapi_example.json"
    )
    expected = "944918b3935fe325ac0b06ec005f71f6efe185bc5b36af808e3314132853232d"

    assert hashlib.sha256((native / source).read_bytes()).hexdigest() == expected
    _wheel_path, wheel_members = _wheel(native)
    _sdist_path, sdist_members = _sdist(native)

    assert wheel_members[wheel_target] == expected
    assert sdist_members[source] == expected


@pytest.mark.parametrize("mutation", ["missing", "wrong_prefix", "packages", "entrypoint"])
def test_missing_or_wrong_native_config_is_detected_by_real_build(contexts, mutation):
    native, _legacy, scratch = contexts
    assert (native / "hatch.toml").is_file(), "native Hatch configuration is required"
    broken = _clone(native, scratch / mutation)
    config = broken / "hatch.toml"
    if mutation == "missing":
        config.unlink()
    elif mutation == "wrong_prefix":
        _replace(config, config.read_text().replace("[build", "[tool.hatch.build"))
    elif mutation == "packages":
        _replace(
            config, config.read_text().replace('["src/polisyos", "tools"]', '["src/polisyos"]')
        )
    else:
        manifest = broken / "pyproject.toml"
        _replace(manifest, manifest.read_text().replace('polisyos-tools = "tools.cli:main"\n', ""))
    _, expected = _wheel(native)
    try:
        wheel, observed = _wheel(broken)
    except ValueError as error:
        assert mutation in {"missing", "wrong_prefix"}
        print(f"{mutation}: backend rejected: {error}")
    else:
        assert observed != expected or wheel.parent.relative_to(broken) != Path("_build/dist")
        print(f"{mutation}: backend artifact differs from the legacy contract")


def _check_cpu_release_inputs(recipe: str, selection: str) -> None:
    """Keep the OCI inputs independent of tag movement and checkout contents."""
    lines = [
        shlex.split(line)
        for line in recipe.splitlines()
        if line.startswith(("FROM ", "COPY ", "USER "))
    ]
    assert [line[1:] for line in lines if line[0] == "FROM"] == [
        [
            "ghcr.io/astral-sh/uv:0.9.21@sha256:8457aeb39eafd82427caaa7bd394238ca902dda89d6cc4fa057c98669dae32b1",
            "AS",
            "uv",
        ],
        [
            "python:3.14.3-slim-trixie@sha256:f9d27fe06a2a3eff6d0dd4ee01c96efc6fb7c752670ba8582f2ee2f4383bc6c3",
            "AS",
            "cpu-reproducible",
        ],
    ]
    inputs = {
        "pyproject.toml",
        "uv.lock",
        "vendor/wheels/odfpy-1.4.1-py2.py3-none-any.whl",
        "_build/dist/policy_engine-0.1.0-py3-none-any.whl",
    }
    assert {
        name
        for line in lines
        if line[0] == "COPY" and not line[1].startswith("--from=")
        for name in line[1:-1]
    } == inputs
    assert selection.splitlines()[0] == "**"
    assert set(selection.splitlines()[1:]) == {"!" + name for name in inputs}
    assert [line[1:] for line in lines if line[0] == "USER"] == [["10001:10001"]]


def test_cpu_release_rejects_unchanged_tag_with_substituted_digest():
    recipe = (ROOT / "Dockerfile.reproducible").read_text()
    selection = (ROOT / "Dockerfile.reproducible.dockerignore").read_text()
    _check_cpu_release_inputs(recipe, selection)
    for line in recipe.splitlines():
        if line.startswith("FROM "):
            digest = line.split("@sha256:")[1].split()[0]
            with pytest.raises(AssertionError):
                _check_cpu_release_inputs(recipe.replace(digest, "0" * 64), selection)
    with pytest.raises(AssertionError):
        _check_cpu_release_inputs(recipe, selection + "!src/\n")


def test_gcp_archive_carries_buildable_native_config(contexts):
    native, _legacy, scratch = contexts
    assert (native / "hatch.toml").is_file(), "native Hatch configuration is required"
    workspace = scratch / "cloud"
    workspace.mkdir()
    product = _clone(native, workspace / "policy-engine")
    shutil.copyfile(ROOT / "uv.lock", product / "uv.lock")
    _commit_gcp_source_fixture(workspace)
    output = workspace / "archives"
    result = subprocess.run(
        ["bash", str(product / "ops/cloud/gcp/package_repo.sh")],
        cwd=product,
        env={**os.environ, "OUT_DIR": str(output), "UPLOAD": "0"},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    (archive_path,) = output.glob("*.tar.gz")
    extracted = workspace / "extracted"
    with tarfile.open(archive_path) as archive:
        archive.extractall(extracted, filter="data")
    wheel, observed = _wheel(extracted / "policy-engine")
    _, expected = _wheel(native)
    assert observed == expected
    assert wheel.parent.relative_to(extracted / "policy-engine") == Path("_build/dist")


@pytest.mark.parametrize("kind", ["missing", "directory"])
def test_context_rejects_nonfile_tracked_input(tmp_path, tmp_path_factory, monkeypatch, kind):
    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init", "--quiet", str(source)], check=True)
    (source / "pyproject.toml").write_text('[project]\nname = "fixture"\nversion = "0"\n')
    (source / "hatch.toml").write_text("[build.targets.wheel]\nforce-include = {}\n")
    declared = source / "docs/evidence.txt"
    declared.parent.mkdir()
    declared.write_text("declared evidence\n")
    subprocess.run(
        [
            "git",
            "-C",
            str(source),
            "add",
            "pyproject.toml",
            "hatch.toml",
            "docs/evidence.txt",
        ],
        check=True,
    )
    declared.unlink()
    if kind == "directory":
        declared.mkdir()
    monkeypatch.setitem(globals(), "ROOT", source)
    with pytest.raises(
        AssertionError, match=r"missing or non-file packaging input: docs/evidence\.txt"
    ):
        contexts.__wrapped__(tmp_path_factory)
