"""Root and package-layout gates for the package-import report."""

from __future__ import annotations

import ast
import json
import subprocess
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from tools.quality.validation import architecture_report_only_contracts
from tools.quality.validation.package_import_size_ratchet import (
    as_int as _as_int,
)
from tools.quality.validation.package_import_size_ratchet import (
    date_is_after as _date_is_after,
)
from tools.quality.validation.package_import_size_ratchet import (
    read_toml as _read_toml,
)

IGNORED_TOP_LEVEL_ROOTS = {
    ".cursor",
    ".devcontainer",
    ".git",
    ".hypothesis",
    ".mypy_cache",
    ".polisyos",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    ".vscode",
    "_build",
    "_cache",
    "__pycache__",
    "node_modules",
}
SCHEMA_DATA_SUFFIXES = {".json", ".md", ".toml", ".yaml", ".yml"}
SCHEMA_PYTHON_CACHE_SUFFIXES = {".pyc", ".pyo"}
MEASUREMENT = {
    "measured": "Declared package/import contracts, static source graph and size ratchets; "
    "top-level directory presence and tracked Python root classification.",
    "omission": "Not measured: runtime import execution, framework invocation, semantic "
    "correctness, dependency installation, or hosted CI. Root Python classification excludes "
    "untracked and ignored Python; absent local-only roots are not inspected.",
}


@dataclass(frozen=True)
class Finding:
    check: str
    subject: str
    message: str
    detail: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "check": self.check,
            "subject": self.subject,
            "message": self.message,
            "detail": self.detail,
        }


def _check_importable_root_contracts(
    repo_root: Path, *, measurement: dict[str, Any] | None = None
) -> list[Finding]:
    contracts_path = repo_root / "architecture" / "policies" / "directory_contracts.toml"
    data = _read_toml(contracts_path)
    tracked = subprocess.run(  # noqa: S603
        ["git", "ls-files", "-z"],  # noqa: S607
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split("\0")
    contracts = {str(item.get("path", "")): item for item in data.get("contract", [])}
    non_product_roots = {
        str(item.get("path", "")): item for item in data.get("non_product_python_root", [])
    }
    findings: list[Finding] = []
    unmeasured_local_roots: list[str] = []
    for child in sorted(path for path in repo_root.iterdir() if path.is_dir()):
        name = child.name
        if name in IGNORED_TOP_LEVEL_ROOTS or (name.startswith(".") and name != ".polisyos"):
            continue
        if name not in contracts:
            findings.append(
                Finding(
                    "importable-root-contracts",
                    name,
                    "top-level importable or namespace-capable root lacks a directory contract",
                )
            )
            continue
        if name == "src":
            continue
        py_files = [
            path for path in tracked if path.startswith(name + "/") and path.endswith(".py")
        ]
        init_files = [path for path in py_files if path.endswith("/__init__.py")]
        if (py_files or init_files) and name not in non_product_roots:
            findings.append(
                Finding(
                    "importable-root-contracts",
                    name,
                    "importable Python root outside src/polisyos lacks "
                    "non_product_python_root policy",
                    f"tracked_python_files={len(py_files)} tracked_init_files={len(init_files)}",
                )
            )
    for root, item in sorted(non_product_roots.items()):
        path = repo_root / root
        contract = contracts.get(root, {})
        local_only = (
            contract.get("status") == "local_only"
            and contract.get("topology_commit_policy") == "ignored"
        )
        if not path.exists() and local_only:
            unmeasured_local_roots.append(root)
        elif not path.exists():
            findings.append(
                Finding(
                    "importable-root-contracts",
                    root,
                    "non_product_python_root policy points at a missing root",
                )
            )
        for field in ("policy", "owner", "allowed_reason", "product_import_policy"):
            if not str(item.get(field, "")).strip():
                findings.append(
                    Finding(
                        "importable-root-contracts",
                        root,
                        f"non_product_python_root policy missing `{field}`",
                    )
                )
    if measurement is not None:
        measurement.update(
            python_denominator="git ls-files: tracked .py files only",
            unmeasured_local_roots=unmeasured_local_roots,
            omission=MEASUREMENT["omission"],
        )
    return findings


def _check_schema_only_root(repo_root: Path) -> list[Finding]:
    schema_root = repo_root / "schemas"
    if not schema_root.exists():
        return []
    findings: list[Finding] = []
    for path in sorted(item for item in schema_root.rglob("__pycache__") if item.is_dir()):
        findings.append(
            Finding(
                "schema-only-root",
                _relative(path, repo_root),
                "top-level schemas/ must not contain Python cache residue",
            )
        )
    for path in sorted(item for item in schema_root.rglob("*") if item.is_file()):
        if "__pycache__" in path.parts:
            continue
        if path.name == "__init__.py":
            findings.append(
                Finding(
                    "schema-only-root",
                    _relative(path, repo_root),
                    "top-level schemas/ must not become an importable Python package",
                )
            )
        elif path.suffix == ".py":
            findings.append(
                Finding(
                    "schema-only-root",
                    _relative(path, repo_root),
                    "top-level schemas/ may contain schemas and generated snapshots, not Python code",
                )
            )
        elif path.suffix in SCHEMA_PYTHON_CACHE_SUFFIXES:
            findings.append(
                Finding(
                    "schema-only-root",
                    _relative(path, repo_root),
                    "top-level schemas/ must not contain Python cache residue",
                )
            )
        elif path.suffix not in SCHEMA_DATA_SUFFIXES:
            findings.append(
                Finding(
                    "schema-only-root",
                    _relative(path, repo_root),
                    "top-level schemas/ may contain only schema data, manifests, snapshots, "
                    "and schema documentation",
                )
            )
        if path.suffix == ".py":
            for module in _python_product_imports(path):
                findings.append(
                    Finding(
                        "schema-only-root",
                        _relative(path, repo_root),
                        "top-level schemas/ Python residue must not import product modules",
                        module,
                    )
                )
    return findings


def _python_product_imports(path: Path) -> list[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=path.as_posix())
    except SyntaxError:
        return []
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(
                alias.name
                for alias in node.names
                if alias.name == "polisyos" or alias.name.startswith("polisyos.")
            )
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module == "polisyos" or node.module.startswith("polisyos."):
                imports.add(node.module)
    return sorted(imports)


def _check_root_file_exceptions(repo_root: Path) -> list[Finding]:
    layout_path = repo_root / "architecture" / "packages" / "layout.toml"
    if not layout_path.exists():
        return []
    layout = _read_toml(layout_path)
    defaults = layout.get("defaults", {})
    allowed_files = {
        str(item) for item in defaults.get("allowed_root_py_files", ["__init__.py", "api.py"])
    }
    exceptions = {str(item.get("path", "")): item for item in layout.get("root_file_exception", [])}
    active_exception_paths = {
        rel for rel, item in exceptions.items() if _root_file_exception_is_active(item)
    }
    registered_shims = _registered_shim_paths(repo_root)
    findings: list[Finding] = []
    for rel, item in sorted(exceptions.items()):
        if not rel:
            findings.append(
                Finding("root-file-exception", "architecture/packages/layout.toml", "empty path")
            )
            continue
        for field in ("owner", "sunset", "reason"):
            if not str(item.get(field, "")).strip():
                findings.append(
                    Finding("root-file-exception", rel, f"root-file exception missing `{field}`")
                )
        sunset = str(item.get("sunset", "")).strip()
        if sunset and not _root_file_exception_sunset_is_active(sunset):
            findings.append(
                Finding(
                    "root-file-exception",
                    rel,
                    "root-file exception sunset is expired or invalid",
                    sunset,
                )
            )
        if not (repo_root / rel).exists():
            findings.append(
                Finding("root-file-exception", rel, "root-file exception path is missing")
            )

    source_root = repo_root / "src" / "polisyos"
    if not source_root.exists():
        return findings
    for path in sorted(source_root.glob("*/*.py")):
        rel = _relative(path, repo_root)
        if path.name in allowed_files or rel in allowed_files:
            continue
        if rel in registered_shims:
            continue
        if rel in active_exception_paths:
            continue
        findings.append(
            Finding(
                "root-file-exception",
                rel,
                "package root Python file is neither an allowed facade, registered shim, "
                "nor dated root-file exception",
            )
        )
    return findings


def _check_scientist_first_level_roots(repo_root: Path) -> list[Finding]:
    scientist_root = repo_root / "src" / "polisyos" / "scientist"
    contract_path = repo_root / "architecture" / "packages" / "scientist.toml"
    if not scientist_root.exists() or not contract_path.exists():
        return []
    contract = _read_toml(contract_path)
    layout = contract.get("layout", {})
    canonical = set(layout.get("canonical_first_level_roots", []))
    canonical.update(_first_level_scientist_roots(layout.get("implementation_roots", [])))
    compatibility = set(_first_level_scientist_roots(layout.get("compatibility_shim_roots", [])))
    ignored = {str(item) for item in layout.get("ignored_first_level_roots", [])}
    cap = _as_int(layout.get("canonical_first_level_root_cap")) or len(canonical)
    findings: list[Finding] = []
    if len(canonical) > cap:
        findings.append(
            Finding(
                "scientist-layout",
                "architecture/packages/scientist.toml",
                "Scientist canonical first-level root count exceeds the configured cap",
                f"canonical={len(canonical)} cap={cap}",
            )
        )
    for path in sorted(item for item in scientist_root.iterdir() if item.is_dir()):
        rel = _relative(path, repo_root)
        if path.name in ignored:
            continue
        if rel in canonical or rel in compatibility:
            continue
        findings.append(
            Finding(
                "scientist-layout",
                rel,
                "Scientist first-level root is not canonical, registered compatibility debt, "
                "or explicitly ignored",
            )
        )
    return findings


def _check_scientist_root_python_files(repo_root: Path) -> list[Finding]:
    scientist_root = repo_root / "src" / "polisyos" / "scientist"
    contract_path = repo_root / "architecture" / "packages" / "scientist.toml"
    if not scientist_root.exists() or not contract_path.exists():
        return []

    contract = _read_toml(contract_path)
    layout = contract.get("layout", {})
    status = str(layout.get("status", ""))
    allowed_names = _allowed_root_py_filenames(repo_root)
    compatibility_paths = {str(item) for item in layout.get("compatibility_shim_roots", [])}
    registered_shims = _registered_shim_paths(repo_root)
    wave2_debt = _scientist_root_facade_debt(contract)

    findings: list[Finding] = _check_scientist_root_facade_debt_entries(
        repo_root,
        contract,
        registered_shims=registered_shims,
        compatibility_paths=compatibility_paths,
    )
    if status == "resolved_root_facade" and wave2_debt:
        findings.append(
            Finding(
                "scientist-root-file",
                "architecture/packages/scientist.toml",
                "resolved_root_facade may not retain Scientist Wave 2 root file debt",
                f"debt_count={len(wave2_debt)}",
            )
        )
    for path in sorted(scientist_root.glob("*.py")):
        rel = _relative(path, repo_root)
        if path.name in allowed_names:
            continue
        if status == "resolved_root_facade" and rel in registered_shims:
            continue
        if rel in wave2_debt and rel in registered_shims:
            continue
        findings.append(
            Finding(
                "scientist-root-file",
                rel,
                "Scientist root Python file is neither an allowed facade nor a registered "
                "compatibility shim",
            )
        )
    return findings


def _check_scientist_root_facade_debt_entries(
    repo_root: Path,
    contract: dict[str, Any],
    *,
    registered_shims: set[str],
    compatibility_paths: set[str],
) -> list[Finding]:
    findings: list[Finding] = []
    for item in contract.get("root_facade_wave2_debt", []):
        if not isinstance(item, dict):
            findings.append(
                Finding(
                    "scientist-root-file",
                    "architecture/packages/scientist.toml",
                    "Scientist root-facade debt entry must be a table",
                )
            )
            continue
        rel = str(item.get("path", ""))
        subject = rel or "architecture/packages/scientist.toml"
        for field in ("path", "target_path", "owner", "wave", "sunset", "reason"):
            if not str(item.get(field, "")).strip():
                findings.append(
                    Finding(
                        "scientist-root-file",
                        subject,
                        f"Scientist root-facade Wave 2 debt missing `{field}`",
                    )
                )
        if not rel:
            continue
        if not rel.startswith("src/polisyos/scientist/") or not rel.endswith(".py"):
            findings.append(
                Finding(
                    "scientist-root-file",
                    rel,
                    "Scientist root-facade Wave 2 debt must point at a root Python file",
                )
            )
        path = repo_root / rel
        if not path.exists():
            findings.append(
                Finding(
                    "scientist-root-file",
                    rel,
                    "Scientist root-facade Wave 2 debt path is missing",
                )
            )
        elif path.parent != repo_root / "src" / "polisyos" / "scientist":
            findings.append(
                Finding(
                    "scientist-root-file",
                    rel,
                    "Scientist root-facade Wave 2 debt must remain at the package root",
                )
            )
        sunset = str(item.get("sunset", ""))
        if sunset and not _date_is_today_or_future(sunset):
            findings.append(
                Finding(
                    "scientist-root-file",
                    rel,
                    "Scientist root-facade Wave 2 debt sunset is expired or invalid",
                    sunset,
                )
            )
        if rel not in registered_shims:
            findings.append(
                Finding(
                    "scientist-root-file",
                    rel,
                    "Scientist root-facade Wave 2 debt must be backed by a registered shim",
                )
            )
        if rel in compatibility_paths:
            findings.append(
                Finding(
                    "scientist-root-file",
                    rel,
                    "Scientist root-facade Wave 2 debt must not be listed as a "
                    "compatibility shim root",
                )
            )
    return findings


def _check_single_file_shell_packages(repo_root: Path) -> list[Finding]:
    policy_source, contract = _single_file_shell_policy_contract(repo_root)
    if policy_source is None:
        return []

    policy = contract.get("single_file_shell_package_policy", {})
    if policy.get("status") != "fail_closed":
        return []

    scope_roots = [str(item).rstrip("/") for item in policy.get("scope_roots", []) if item]
    max_python_files = _as_int(policy.get("max_python_files")) or 1
    allowed_facades = {
        str(item).rstrip("/") for item in policy.get("allowed_facade_packages", []) if item
    }
    exception_required_fields = [
        str(item)
        for item in policy.get(
            "exception_required_fields",
            policy.get("required_fields", ["path", "owner", "sunset", "reason"]),
        )
    ]
    latest_allowed_sunset = str(
        policy.get(
            "latest_allowed_sunset",
            policy.get("wrapper_only_created_from_loose_file_disallowed_after", ""),
        )
    )
    exceptions = _single_file_shell_package_exceptions(contract)
    readme_policy = _single_file_shell_local_documentation_policy(repo_root)
    new_contract_message = policy_source.name == "package_import.toml"

    findings: list[Finding] = []
    for rel, item in sorted(exceptions.items()):
        if not rel:
            findings.append(
                Finding(
                    "single-file-shell-package",
                    _relative(policy_source, repo_root),
                    "single-file shell package exception has an empty path",
                )
            )
            continue
        for field in exception_required_fields:
            if not str(item.get(field, "")).strip():
                findings.append(
                    Finding(
                        "single-file-shell-package",
                        rel,
                        f"single-file shell package exception missing `{field}`",
                    )
                )
        sunset = str(item.get("sunset", ""))
        if sunset and not _date_is_today_or_future(sunset):
            findings.append(
                Finding(
                    "single-file-shell-package",
                    rel,
                    "single-file shell package exception sunset is expired or invalid",
                    sunset,
                )
            )
        if sunset and latest_allowed_sunset and _date_is_after(sunset, latest_allowed_sunset):
            findings.append(
                Finding(
                    "single-file-shell-package",
                    rel,
                    "single-file shell package exception sunset must be no later than "
                    "the Wave 3 cutoff",
                    f"sunset={sunset} cutoff={latest_allowed_sunset}",
                )
            )
        smoke_import_test = str(item.get("smoke_import_test", ""))
        if smoke_import_test:
            smoke_finding = _smoke_import_test_finding(repo_root, rel, smoke_import_test)
            if smoke_finding is not None:
                message, detail = smoke_finding
                findings.append(Finding("single-file-shell-package", rel, message, detail))
        if not (repo_root / rel).exists():
            findings.append(
                Finding(
                    "single-file-shell-package",
                    rel,
                    "single-file shell package exception path is missing",
                )
            )

    for scope in scope_roots:
        root = repo_root / scope
        if not root.exists():
            continue
        candidate_dirs = [
            root,
            *sorted(path for path in root.rglob("*") if path.is_dir()),
        ]
        for directory in candidate_dirs:
            if not _is_single_file_shell_package(directory, max_python_files=max_python_files):
                continue
            rel = _relative(directory, repo_root)
            if rel in allowed_facades or rel in exceptions:
                continue
            if _has_intentional_single_file_shell_readme(directory, readme_policy):
                continue
            message = (
                "single-file shell package is neither an allowed facade, locally documented, "
                "nor covered by a dated exception"
                if new_contract_message
                else "single-file shell package is neither an allowed facade nor a dated exception"
            )
            findings.append(
                Finding(
                    "single-file-shell-package",
                    rel,
                    message,
                )
            )
    return findings


def _single_file_shell_policy_contract(repo_root: Path) -> tuple[Path | None, dict[str, Any]]:
    for relative in (
        "architecture/gates/package_import.toml",
        "architecture/packages/layout.toml",
    ):
        path = repo_root / relative
        if not path.exists():
            continue
        contract = _read_toml(path)
        if contract.get("single_file_shell_package_policy"):
            return path, contract
    return None, {}


def _single_file_shell_package_exceptions(
    contract: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    exceptions: dict[str, dict[str, Any]] = {}
    for item in contract.get("single_file_shell_package_exception", []):
        if not isinstance(item, dict):
            continue
        rel = str(item.get("path", "")).rstrip("/")
        exceptions[rel] = item
    for group in contract.get("single_file_shell_package_exception_group", []):
        if not isinstance(group, dict):
            continue
        for path in group.get("paths", []):
            rel = str(path).rstrip("/")
            expanded = {
                key: value
                for key, value in group.items()
                if key not in {"paths", "id", "description"}
            }
            expanded["path"] = rel
            exceptions[rel] = expanded
    return exceptions


def _single_file_shell_local_documentation_policy(repo_root: Path) -> dict[str, list[str]]:
    path = repo_root / "architecture" / "policies" / "directory_contracts.toml"
    section: dict[str, Any] = {}
    if path.exists():
        section = _read_toml(path).get("single_file_shell_package_local_documentation", {})
    documents = [
        str(item)
        for item in section.get("accepted_local_documents", ["README.md"])
        if str(item).strip()
    ]
    markers = [
        str(item).lower()
        for item in section.get("required_markers", ["single module", "intentional"])
        if str(item).strip()
    ]
    return {
        "accepted_local_documents": documents or ["README.md"],
        "required_markers": markers or ["single module", "intentional"],
    }


def _has_intentional_single_file_shell_readme(
    directory: Path,
    policy: dict[str, list[str]],
) -> bool:
    for document in policy["accepted_local_documents"]:
        path = directory / document
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8").lower()
        if all(marker in text for marker in policy["required_markers"]):
            return True
    return False


def _smoke_import_test_finding(
    repo_root: Path,
    package_rel: str,
    nodeid: str,
) -> tuple[str, str] | None:
    path_text = nodeid.split("::", 1)[0]
    path = repo_root / path_text
    if not path.exists():
        return ("single-file shell package exception smoke_import_test path is missing", nodeid)
    if "::" in nodeid and not _pytest_nodeid_exists(path, nodeid.split("::", 1)[1]):
        return (
            "single-file shell package exception smoke_import_test node id is missing",
            nodeid,
        )
    expected_module = _source_package_path_to_module(package_rel)
    if expected_module and expected_module not in path.read_text(encoding="utf-8"):
        return (
            "single-file shell package exception smoke_import_test must reference "
            "the excepted package",
            f"expected={expected_module} nodeid={nodeid}",
        )
    return None


def _pytest_nodeid_exists(path: Path, node_path: str) -> bool:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=path.as_posix())
    except SyntaxError:
        return False

    body: list[ast.stmt] = list(tree.body)
    parts = [_strip_pytest_param(part) for part in node_path.split("::") if part]
    if not parts:
        return True
    for index, part in enumerate(parts):
        match = next(
            (
                node
                for node in body
                if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
                and node.name == part
            ),
            None,
        )
        if match is None:
            return False
        if index == len(parts) - 1:
            return True
        if isinstance(match, ast.ClassDef):
            body = list(match.body)
            continue
        return False
    return False


def _strip_pytest_param(part: str) -> str:
    return part.split("[", 1)[0]


def _source_package_path_to_module(package_rel: str) -> str:
    path = Path(package_rel)
    try:
        relative = path.relative_to("src")
    except ValueError:
        return ""
    return ".".join(relative.parts)


def _check_ir_refs_references_collision(repo_root: Path) -> list[Finding]:
    refs = repo_root / "src" / "polisyos" / "ir" / "refs"
    references = repo_root / "src" / "polisyos" / "ir" / "references"
    if not refs.exists() or not references.exists():
        return []

    contract_path = repo_root / "architecture" / "packages" / "ir.toml"
    contract = _read_toml(contract_path) if contract_path.exists() else {}
    if _has_dated_ir_refs_resolution(contract):
        return []

    return [
        Finding(
            "name-collision",
            "src/polisyos/ir/{refs,references}",
            "IR contains both refs/ and references/ without a dated collision resolution",
        )
    ]


def _registered_shim_paths(repo_root: Path) -> set[str]:
    _, paths = architecture_report_only_contracts._read_shim_disposition(repo_root)
    return paths


def _allowed_root_py_filenames(repo_root: Path) -> set[str]:
    layout_path = repo_root / "architecture" / "packages" / "layout.toml"
    if not layout_path.exists():
        return {"__init__.py", "api.py", "_api.py"}
    layout = _read_toml(layout_path)
    defaults = layout.get("defaults", {})
    return {
        str(item)
        for item in defaults.get("allowed_root_py_files", ["__init__.py", "api.py", "_api.py"])
    }


def _root_file_exception_paths(repo_root: Path) -> set[str]:
    layout_path = repo_root / "architecture" / "packages" / "layout.toml"
    if not layout_path.exists():
        return set()
    layout = _read_toml(layout_path)
    return {
        str(item.get("path", ""))
        for item in layout.get("root_file_exception", [])
        if str(item.get("path", "")) and _root_file_exception_is_active(item)
    }


def _root_file_exception_is_active(item: dict[str, Any]) -> bool:
    return all(str(item.get(field, "")).strip() for field in ("owner", "sunset", "reason")) and (
        _root_file_exception_sunset_is_active(str(item.get("sunset", "")).strip())
    )


def _root_file_exception_sunset_is_active(sunset: str) -> bool:
    try:
        parsed = date.fromisoformat(sunset)
    except ValueError:
        return False
    return parsed.isoformat() == sunset and parsed >= date.today()


def _scientist_root_facade_debt(contract: dict[str, Any]) -> dict[str, dict[str, Any]]:
    debt: dict[str, dict[str, Any]] = {}
    for item in contract.get("root_facade_wave2_debt", []):
        if isinstance(item, dict) and str(item.get("path", "")):
            debt[str(item["path"])] = item
    return debt


def _existing_scientist_duplicate_package_file_pairs(
    repo_root: Path,
    contract: dict[str, Any],
) -> list[dict[str, str]]:
    pairs: list[dict[str, str]] = []
    for item in contract.get("duplicate_package_file_pair", []):
        if not isinstance(item, dict):
            continue
        package_path = str(item.get("package_path", ""))
        file_path = str(item.get("file_path", ""))
        if not package_path or not file_path:
            continue
        if not (repo_root / package_path).exists() or not (repo_root / file_path).exists():
            continue
        pairs.append(
            {
                "package_path": package_path,
                "file_path": file_path,
                "owner": str(item.get("owner", "")),
                "wave": str(item.get("wave", "")),
            }
        )
    return pairs


def _is_single_file_shell_package(directory: Path, *, max_python_files: int) -> bool:
    if not (directory / "__init__.py").is_file():
        return False
    python_files = [path for path in sorted(directory.glob("*.py")) if not _is_test_module(path)]
    if len(python_files) > max_python_files:
        return False
    child_dirs = [
        child
        for child in directory.iterdir()
        if child.is_dir() and child.name not in {"__pycache__", ".mypy_cache", ".pytest_cache"}
    ]
    return not child_dirs


def _is_test_module(path: Path) -> bool:
    return path.name.startswith("test_") or path.name.endswith("_test.py")


def _has_dated_ir_refs_resolution(contract: dict[str, Any]) -> bool:
    for item in contract.get("allowed_name_collision", []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", ""))
        roots = {str(root) for root in item.get("canonical_roots", [])}
        names_collision = name in {"refs-vs-references", "refs/references", "refs"}
        roots_collision = {
            "src/polisyos/ir/refs",
            "src/polisyos/ir/references",
        } <= roots
        if not names_collision and not roots_collision:
            continue
        if all(str(item.get(field, "")).strip() for field in ("owner", "reason", "sunset")):
            return _date_is_today_or_future(str(item["sunset"]))
    return False


def _first_level_scientist_roots(values: object) -> set[str]:
    roots: set[str] = set()
    if not isinstance(values, list):
        return roots
    prefix = Path("src/polisyos/scientist")
    for value in values:
        path = Path(str(value))
        try:
            relative = path.relative_to(prefix)
        except ValueError:
            continue
        if not relative.parts:
            continue
        roots.add((prefix / relative.parts[0]).as_posix())
    return roots


def _render_examples(value: object) -> str:
    if not isinstance(value, list) or not value:
        return ""
    return json.dumps(value[:5], sort_keys=True)


def _date_is_today_or_future(value: str) -> bool:
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return False
    return parsed >= date.today()


def _resolve(repo_root: Path, path: Path) -> Path:
    return path if path.is_absolute() else repo_root / path


def _relative(path: Path, repo_root: Path) -> str:
    try:
        return path.relative_to(repo_root).as_posix()
    except ValueError:
        return path.as_posix()
