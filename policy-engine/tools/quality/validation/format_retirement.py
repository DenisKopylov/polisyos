"""Measure the bounded format-retirement property for workspace verify.

Negative findings, unexecuted inputs, and an undecidable dynamic target are
different outcomes. Only the fully measured selector can return success.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import tomllib
from collections import Counter
from pathlib import Path
from typing import Any

from tools.lib.fs import (
    active_secure_output_root,
    measured_read_bytes,
    scoped_report_path,
    write_scoped_report_text,
    write_text_exclusive,
)
from tools.quality.validation.format_installed_inventory import installed_distribution
from tools.quality.validation.format_projection_inventory import inspect_projection
from tools.quality.validation.format_python_inventory import inspect_python
from tools.quality.validation.source_census_roles import (
    classify_python_source_role,
    repository_path_census,
)

_PYTHON = {".py", ".pyi"}
_PROJECTIONS = {
    ".json",
    ".toml",
    ".yaml",
    ".yml",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".sql",
}
_POLICIES = (
    "pyproject.toml",
    "hatch.toml",
    "architecture/imports/policy.toml",
    "architecture/public_surface/contract.toml",
    "architecture/shims.toml",
)
_FORMATS = {
    "python": sorted(_PYTHON),
    "projections": sorted(_PROJECTIONS),
    "source": "Git indexed + nonignored untracked under the product, independently walked. No ignored-only subtrees, parent workspaces or external stores.",
    "installed": "Dedicated noneditable target, distribution metadata, RECORD and physical paths, including unexpected files.",
    "excluded": "Console launchers are compared to the selected entry points. Other file types retain byte receipts plus a removed-module and record_session_v1 literal check. No expansion of archives, evidence attachments, compiled extensions or arbitrary runtime code.",
    "limits": "Syntax identifies candidates, not reachability. Entry points are resolved, not invoked. External providers, third-party dependencies and build-tool internals are not certified.",
}


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _empty(root: Path) -> dict[str, Any]:
    return {
        "root": str(root),
        "files": {},
        "findings": [],
        "failures": [],
        "unresolved": [],
        "errors": [],
    }


def _read(root: Path, name: str, row: dict[str, Any]) -> bytes:
    path = root / name
    if (
        path.resolve(strict=True) != path.absolute()
        or not path.is_file()
        or not path.is_relative_to(root)
    ):
        raise ValueError("not an ordinary contained file")
    before = path.stat()
    raw = measured_read_bytes(path)
    row.update(sha256=_sha(raw), size=len(raw))
    after = path.stat()
    if (before.st_ino, before.st_dev, before.st_mtime_ns, before.st_size, before.st_ctime_ns) != (
        after.st_ino,
        after.st_dev,
        after.st_mtime_ns,
        len(raw),
        after.st_ctime_ns,
    ):
        raise ValueError("changed during read")
    return raw


def _check_script(script: bytes, target: str) -> bool:
    """Recognize the direct and uv console launchers without executing installed scripts."""
    module, _, function = target.partition(":")
    if not function.isidentifier() or not all(v.isidentifier() for v in module.split(".")):
        return False
    actual = ast.dump(ast.parse(script))
    header = f"from {module} import {function}\n"
    expected = (
        header + f"{function}()\n",
        "import sys\n"
        + header
        + f"""
if __name__ == "__main__":
    if sys.argv[0].endswith("-script.pyw"):
        sys.argv[0] = sys.argv[0][:-11]
    elif sys.argv[0].endswith(".exe"):
        sys.argv[0] = sys.argv[0][:-4]
    sys.exit({function}())
""",
    )
    return any(actual == ast.dump(ast.parse(candidate)) for candidate in expected)


def _inventory(
    view: dict[str, Any],
    paths: set[str],
    *,
    projected: dict[str, str] | None = None,
    scripts: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Read each selected path, even when its sibling has failed."""
    root = Path(view["root"])
    files = view["files"]
    policy: dict[str, dict[str, Any]] = {}
    for name in sorted(paths):
        canonical = projected.get(name, name) if projected is not None else name
        if projected is not None and name not in projected and name.startswith("polisyos/"):
            canonical = f"src/{name}"
        suffix = Path(name).suffix.casefold()
        is_launcher = scripts is not None and name in scripts
        mode = (
            "python"
            if suffix in _PYTHON or is_launcher
            else "projection"
            if suffix in _PROJECTIONS
            else "bytes_only"
        )
        row = files[name] = {"mode": mode}
        try:
            raw = _read(root, name, row)
            if scripts is not None and name in scripts:
                row["launcher_target"] = scripts[name]
                launcher = root / name
                interpreter = Path(sys.executable)
                shebang = raw.partition(b"\n")[0]
                row["executable"] = os.access(launcher, os.X_OK)
                row["shebang"] = os.fsdecode(shebang)
                row["probe_interpreter"] = str(interpreter)
                # The uv wrapper may select python3 next to the active python.
                # A symlink from a different venv has a different import root.
                allowed = {
                    b"#!" + os.fsencode(path)
                    for path in (interpreter, interpreter.with_name("python3"))
                    if path.is_file() and path.samefile(interpreter)
                }
                if not (
                    row["executable"] and shebang in allowed and _check_script(raw, scripts[name])
                ):
                    view["unresolved"].append(
                        {"path": name, "kind": "launcher_dispatch_not_established"}
                    )
            if name in _POLICIES and projected is None:
                policy[name] = tomllib.loads(raw.decode("utf-8"))
            if mode == "bytes_only":
                # A disabled file or an unsupported language can still carry
                # an old selector. Record its location without inferring execution.
                if any(
                    token in raw.lower()
                    for token in (b"polisyos.common.migrations.manifest", b"record_session_v1")
                ):
                    view["unresolved"].append({"path": name, "kind": "outside_selector_signature"})
                continue
            if mode == "python":
                try:
                    rows = inspect_python(Path(name).name if is_launcher else canonical, raw)
                except IndentationError:
                    if (
                        projected is not None
                        or classify_python_source_role(name) != "research_only"
                    ):
                        raise
                    # Historical indented excerpts are not importable modules.
                    # Preserve original coordinates and disclose the parsed view.
                    fragment = textwrap.dedent(raw.decode("utf-8")).encode()
                    row.update(
                        parsed_view="dedented_research_fragment", parsed_sha256=_sha(fragment)
                    )
                    rows = inspect_python(canonical, fragment)
            else:
                rows = inspect_projection(canonical, raw)
            for fact in rows:
                finding = {"path": name, **fact}
                status = fact["status"]
                if status == "legacy":
                    view["failures"].append(finding)
                elif status == "unresolved_by_construction":
                    view["unresolved"].append(finding)
                elif status not in ("migration_only", "historical", "candidate"):
                    raise ValueError(f"unrecognized classification {status}")
                else:
                    view["findings"].append(finding)
        except (
            AssertionError,
            OSError,
            UnicodeError,
            ValueError,
            RuntimeError,
            SyntaxError,
            KeyError,
            TypeError,
            OverflowError,
        ) as exc:
            row["error"] = f"{type(exc).__name__}: {exc}"
            view["errors"].append(name)
    view["file_types"] = dict(sorted(Counter(Path(p).suffix or "<none>" for p in files).items()))
    view["selector_counts"] = dict(Counter(v["mode"] for v in files.values()))
    return policy


def _contract(
    source: dict[str, Any], policy: dict[str, dict[str, Any]]
) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Read the current project, packaging, API, and explicit compatibility owners."""
    files = source["files"]
    project = policy["pyproject.toml"]["project"]
    entries = {"console_scripts": project["scripts"], **project["entry-points"]}
    source["entry_points"] = entries
    imports = policy["architecture/imports/policy.toml"]
    surface = policy["architecture/public_surface/contract.toml"]
    public = surface["public_surface"]
    shims = policy["architecture/shims.toml"]["shim"]
    source["compatibility"] = [
        {k: item[k] for k in ("id", "source_path", "target_path", "type")} for item in shims
    ]
    source["generated"] = {
        item["id"]: item["outputs"] for item in surface["generated_artifact_family"]
    }
    source["import_roots"] = imports["roots"]["known"]
    if (
        not source["import_roots"]
        or not entries["console_scripts"]
        or not source["generated"]
        or public["last_mile_import_map"].split("#")[0] != "architecture/shims.toml"
        or imports["policy"]["internal_prefix"] != "polisyos"
    ):
        raise ValueError("incomplete owner or import policy")
    generated = {out for outputs in source["generated"].values() for out in outputs}
    for name in sorted({*generated, public["inventory"]} - files.keys()):
        source["errors"].append(f"missing generated output: {name}")
    wheel = policy["hatch.toml"]["build"]["targets"]["wheel"]
    mapping: dict[str, str] = {}
    for package in wheel["packages"]:
        members = [name for name in files if name.startswith(f"{package}/")]
        if not members:
            raise ValueError(f"empty wheel package: {package}")
        for name in members:
            destination = Path(package).name + name[len(package) :]
            if destination in mapping:
                raise ValueError(f"ambiguous package member: {destination}")
            mapping[destination] = name
    for name, destination in wheel.get("force-include", {}).items():
        if name not in files or (destination in mapping and mapping[destination] != name):
            raise ValueError(f"missing or ambiguous forced member: {name}")
        mapping[destination] = name
    if not {"tools/cli.py", "polisyos/__init__.py"} <= mapping.keys():
        raise ValueError("package inventory incomplete")
    return mapping, {group: rows for group, rows in entries.items() if rows}


def _compare(source: dict[str, Any], installed: dict[str, Any], mapping: dict[str, str]) -> None:
    files = installed["files"]
    for dest, name in sorted(mapping.items()):
        if dest not in files:
            installed["errors"].append(f"missing release member: {dest}")
        elif files[dest].get("sha256") != source["files"][name].get("sha256"):
            installed["failures"].append(f"source bytes differ: {dest}")
    for extra in sorted(set(files) - mapping.keys()):
        if extra.startswith(("polisyos/", "tools/")) or Path(extra).suffix.lower() in _PYTHON | {
            ".so",
            ".pyd",
            ".pth",
            ".pyc",
        }:
            installed["failures"].append(f"unexpected package member: {extra}")


def probe_examples(root: Path, files: dict[str, Any] | None = None) -> dict[str, Any]:
    """Select the existing working input and independent golden for each exercised owner."""

    def read(name: str) -> tuple[bytes, str]:
        receipt: dict[str, Any] = {}
        raw = _read(root, name, receipt)
        digest = receipt["sha256"]
        if files is not None and files.get(name, {}).get("sha256") != digest:
            raise ValueError(f"probe input changed: {name}")
        return raw, digest

    manifest, digest = read("tests/_data/migrations/manifest.json")
    corpus = json.loads(manifest)
    result: dict[str, Any] = {"manifest_sha256": digest}
    for family in ("dataset_manifest", "record_session"):
        (pair,) = (
            p for p in corpus["fixtures"] if p["family"] == family and p["control_set"] == "working"
        )
        examples: dict[str, Any] = {"fixture_id": pair["fixture_id"]}
        for role, prefix in (("source", "tests/_data/"), ("expected", "tests/_golden/")):
            name = pair[role]["path"]
            if not name.startswith(prefix):
                raise ValueError(f"wrong fixture role: {name}")
            raw, measured = read(name)
            if measured != pair[role]["sha256"]:
                raise ValueError(f"wrong fixture content: {name}")
            examples[role] = json.loads(raw)
        result[family] = examples
    return result


# Use a fresh interpreter for each origin. In particular an editable module
# already imported by the dispatcher cannot stand in for the installed copy.
_OBSERVE = """
import hashlib,json,sys
from importlib.metadata import EntryPoint
from pathlib import Path
root = Path(sys.argv[1])
sys.path[:0]=[str(root/'src'),str(root)] if sys.argv[2]=="source" else [str(root)]
from tools.quality.validation.format_owner_probe import probe_owners
inputs=json.load(sys.stdin)
report=probe_owners(root,examples=inputs["examples"])
bound=report["entry_points"]=[]
for group,rows in inputs["entries"].items():
    for name,target in rows.items():
        ep=EntryPoint(group=group,name=name,value=target)
        if not target.startswith(("polisyos.","tools.")):
            report["unresolved"].append("external entry point: "+target)
            continue
        try:
            value=ep.load()
            origin=Path(sys.modules[ep.module].__file__).resolve(strict=True)
            bound.append([group,name,target,str(origin.relative_to(root))])
            if group=="console_scripts" and not callable(value):
                report["failures"].append("noncallable script: "+name)
        except Exception as exc:
            report["unresolved"].append(f"entry point {group}.{name}: {type(exc).__name__}: {exc}")
origins=report["first_party_modules"]={}
for name,module in tuple(sys.modules.items()):
    if name.split(".")[0] not in ("tools","polisyos") or module is None:
        continue
    path=getattr(module,"__file__",None)
    if not path:
        if not all(Path(x).resolve().is_relative_to(root) for x in getattr(module,"__path__",())):
            report["failures"].append("foreign namespace: "+name)
        continue
    where=Path(path).resolve(strict=True)
    if not where.is_relative_to(root):
        report["failures"].append("foreign module: "+name)
    else:
        origins[name]=[str(where.relative_to(root)),hashlib.sha256(where.read_bytes()).hexdigest()]
print(json.dumps(report,sort_keys=True))
"""


_REQUIRED_CHECKS = frozenset(
    {
        "selected_module_origins_and_bytes",
        "dataset_manifest_current_owner_accepts",
        "document_references_accepts_current_owner_target",
        "selected_legacy_migration_reaches_owner_consumer",
        "partial_legacy_conversion_not_admitted",
        "current_aliases_refused_by_owner_and_consumer",
        "required_field_removal_refused",
        "replay_session_current_and_old_fixture_shape",
    }
)


def _probe(
    view: dict[str, Any], label: str, entries: dict[str, dict[str, str]], examples: dict[str, Any]
) -> None:
    root = Path(view["root"])
    result = subprocess.run(  # noqa: S603 - fixed interpreter and internal observer
        [
            sys.executable,
            "-I",
            "-B",
            "-X",
            f"pycache_prefix={root}/.format-probe-{os.getpid()}",
            "-c",
            _OBSERVE,
            str(root),
            label,
        ],
        cwd=root,
        text=True,
        capture_output=True,
        check=False,
        input=json.dumps({"entries": entries, "examples": examples}),
    )
    if result.returncode:
        view["errors"].append(f"owner probe exited {result.returncode}: {result.stderr[-1600:]}")
        return
    probe = json.loads(result.stdout)
    view["probe"] = probe
    checks = probe["checks"]
    ids = [item["id"] for item in checks]
    if (
        probe["profile"] != label
        or len(set(ids)) != len(ids)
        or not _REQUIRED_CHECKS.issubset(ids)
        or not probe["reads"]
        or not probe["first_party_modules"]
    ):
        view["errors"].append("owner observation incomplete")
    if any(item["passed"] is not True for item in checks):
        view["failures"].append("semantic owner refusal")
    observed_files = dict(probe["first_party_modules"].values())
    for row in probe["reads"]:
        if not row["sha256"] or observed_files.get(row["path"]) != row["sha256"]:
            view["failures"].append(f"owner read differs from loaded module: {row['path']}")
    selected = {
        (group, name, target) for group, rows in entries.items() for name, target in rows.items()
    }
    if {(group, name, target) for group, name, target, _ in probe["entry_points"]} != selected:
        view["unresolved"].append("official entry points not all resolved")
    for module, (name, digest) in probe["first_party_modules"].items():
        if view["files"].get(name, {}).get("sha256") != digest:
            view["failures"].append(f"unbound import: {module} at {name}")
    view["failures"].extend(probe["failures"])
    view["unresolved"].extend(probe["unresolved"])


def _status(*views: dict[str, Any]) -> str:
    if any(v["failures"] for v in views):
        return "fail"
    if any(v["errors"] for v in views):
        return "UNRUN"
    return "blocked" if any(v["unresolved"] for v in views) else "pass"


def _seal(report: dict[str, Any]) -> dict[str, Any]:
    views = (report["source"], report["installed"])
    for view in views:
        view["unresolved"].extend(
            {"kind": "unmeasured_input", "detail": error} for error in view["errors"]
        )
        view["status"] = _status(view)
        view["coverage"] = "UNRUN" if view["errors"] else "measured"
        view["unresolved_by_construction"] = view.pop("unresolved")
    report["coverage"] = "UNRUN" if any(v["errors"] for v in views) else "measured"
    report["status"] = next(
        status
        for status in ("fail", "UNRUN", "blocked", "pass")
        if any(v["status"] == status for v in views)
    )
    return report


def inspect_formats(root: Path, site: Path) -> dict[str, Any]:
    """Compare full denominators and run actual owners only on reconciled origin paths."""
    root = root.resolve(strict=True)
    source = _empty(root)
    installed = _empty(site.absolute())
    report = {"selectors": _FORMATS, "source": source, "installed": installed}
    mapping: dict[str, str] = {}
    examples: dict[str, Any] = {}
    entries: dict[str, dict[str, str]] = {}
    try:
        census = repository_path_census(root)
        source["indexed"] = len(census.indexed_paths)
        source["ignored_but_indexed"] = sorted(census.ignored_indexed_paths)
        source["untracked"] = sorted(census.git_paths - census.indexed_paths)
        source["missing_on_disk"] = sorted(census.git_paths - census.filesystem_paths)
        source["missing_from_git_selection"] = sorted(census.filesystem_paths - census.git_paths)
        if census.git_paths != census.filesystem_paths:
            source["errors"].append("Git and filesystem denominator mismatch")
        policy = _inventory(source, set(census.git_paths | census.filesystem_paths))
        mapping, entries = _contract(source, policy)
        report["package_sources"] = mapping
        examples = probe_examples(root, source["files"])
        report["owner_inputs"] = {
            "manifest_sha256": examples["manifest_sha256"],
            "fixtures": [
                examples[family]["fixture_id"] for family in ("dataset_manifest", "record_session")
            ],
        }
    except (OSError, ValueError, RuntimeError, AssertionError, KeyError, TypeError) as exc:
        source["errors"].append(f"source inventory: {type(exc).__name__}: {exc}")
    try:
        if site.resolve(strict=True) != site.absolute() or not site.is_dir():
            raise ValueError("invalid site")
        dist = installed_distribution(site.absolute())
        installed["distribution"] = dist
        for key in ("errors", "unresolved", "failures"):
            installed[key].extend(dist[key])
        scripts = {
            f"bin/{name}": target for name, target in entries.get("console_scripts", {}).items()
        }
        _inventory(installed, set(dist["paths"]), projected=mapping, scripts=scripts)
        for missing in sorted(scripts.keys() - installed["files"].keys()):
            installed["errors"].append(f"script absent: {missing}")
        for name, digest in dist["hashes"].items():
            if installed["files"].get(name, {}).get("sha256") != digest:
                installed["failures"].append(f"RECORD read mismatch: {name}")
        if mapping:
            _compare(source, installed, mapping)
            if dist["entries"] != entries:
                installed["failures"].append("official entry points differ from pyproject")
        else:
            installed["errors"].append("source package selection unavailable")
    except (OSError, ValueError, RuntimeError, AssertionError, KeyError, TypeError) as exc:
        installed["errors"].append(f"installed inventory: {type(exc).__name__}: {exc}")
    for label, view in (("source", source), ("installed", installed)):
        if view["errors"] or view["failures"] or not entries or not examples:
            view["errors"].append("owner execution withheld for incomplete or mismatched origin")
            continue
        try:
            _probe(view, label, entries, examples)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            view["errors"].append(f"owner execution: {type(exc).__name__}: {exc}")
    return _seal(report)


def _build(root: Path, scratch: Path, uv: tuple[str, ...]) -> dict[str, Any]:
    """Construct a private noneditable site from the current project, offline."""
    site = scratch / "site"
    steps = []
    build = [*uv, "build", "--offline", "--wheel", "--out-dir", str(scratch)]
    try:
        for action in ("build", "install"):
            if action == "build":
                command = build
            else:
                (wheel,) = scratch.glob("*.whl")
                command = [
                    *uv,
                    "pip",
                    "install",
                    "--offline",
                    "--no-deps",
                    "--link-mode",
                    "copy",
                    "--target",
                    str(site),
                    str(wheel),
                ]
            completed = subprocess.run(
                command, cwd=root, capture_output=True, text=True, check=False
            )  # noqa: S603 - resolved workspace uv
            steps.append(
                {"argv": command, "code": completed.returncode, "stderr": completed.stderr[-1800:]}
            )
            if completed.returncode:
                break
    except (OSError, ValueError) as exc:
        steps.append({"error": str(exc)})
    report = inspect_formats(root, site)
    report["build"] = steps
    if steps[-1].get("code") != 0:
        installed = report["installed"]
        installed["errors"].append("offline package build or installation incomplete")
        installed["coverage"] = report["coverage"] = "UNRUN"
        if installed["status"] != "fail":
            installed["status"] = "UNRUN"
        if report["status"] != "fail":
            report["status"] = "UNRUN"
    return report


def verify_formats(
    root: Path, *, site: Path | None, destination: Path | None, uv: tuple[str, ...]
) -> int:
    """Publish the full evidence once and print a digest-bound summary."""
    if site is None:
        with tempfile.TemporaryDirectory(prefix="policy-format-") as folder:
            report = _build(root, Path(folder).resolve(), uv)
    else:
        report = inspect_formats(root, site)
    raw = json.dumps(report, sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n"
    target = scoped_report_path(
        "workspace-verify-formats",
        destination or Path("_build/.tmp/last-mile/format-retirement.json"),
    )
    if destination is not None and active_secure_output_root() is None:
        write_text_exclusive(target, raw)
    else:
        write_scoped_report_text(target, raw)
    summary = {k: report[k] for k in ("status", "coverage", "selectors")}
    summary["evidence"] = {"path": str(target.absolute()), "sha256": _sha(raw.encode())}
    for label in ("source", "installed"):
        view = report[label]
        summary[label] = {
            "root": view["root"],
            "files": len(view["files"]),
            "read": sum("sha256" in item for item in view["files"].values()),
            "file_types": view.get("file_types", {}),
            "selector_counts": view.get("selector_counts", {}),
            "status": view["status"],
            "coverage": view["coverage"],
            **{key: len(view[key]) for key in ("failures", "errors", "unresolved_by_construction")},
        }
    print(json.dumps(summary, sort_keys=True))
    return {"pass": 0, "fail": 1, "blocked": 2, "UNRUN": 3}[report["status"]]
