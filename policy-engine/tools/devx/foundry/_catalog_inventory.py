"""Read the installed Foundry registry and resolve its declared Python inputs."""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import sys
import tomllib
from collections import Counter, defaultdict
from contextlib import redirect_stdout
from dataclasses import asdict, dataclass
from importlib.metadata import packages_distributions
from pathlib import Path
from typing import TYPE_CHECKING, Any

from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from polisyos.foundry.methods.backends.runtime_fingerprint import runtime_stack_for, safe_version
from polisyos.foundry.methods.catalog import ensure_all_methods_registered
from polisyos.foundry.methods.catalog.dependency_profile import (
    DependencyProfileDiscriminant,
    decode_dependency_profile_registry_toml,
    resolve_dependency_discriminant,
    resolve_profile_declaration_for_purpose,
)
from polisyos.foundry.methods.selection.registry import registry_scope
from tools.lib.fs import measure_file_reads, measured_read_bytes

if TYPE_CHECKING:
    from polisyos.foundry.extensions.registry import FoundryExtensionRegistryReport
    from polisyos.foundry.methods.selection.registry import MethodRegistry


@dataclass(frozen=True)
class MethodDependency:
    """One live versioned registration and its observed implementation."""

    fqn: str
    implementation: str | None
    source_sha256: str | None
    backend: str
    input_slots: tuple[tuple[str, str, str | None, str | None], ...]
    parameter_names: tuple[str, ...]
    default_worker_profile: str | None
    default_profile_limitation: str | None
    declared_required: tuple[str, ...]
    module_required: tuple[str, ...]
    unresolved_module_imports: tuple[str, ...]
    conditional_or_nested_imports: tuple[str, ...]
    required: tuple[str, ...]
    optional: tuple[str, ...]
    runtime_stack: tuple[str, ...]
    profile_id: str
    outside_profile: tuple[str, ...]
    missing_required: tuple[str, ...]
    version_mismatch: tuple[str, ...]
    overlapping_roles: tuple[str, ...]
    missing_optional: tuple[str, ...]
    error: str | None


def _distribution(name: str) -> str:
    # Match the catalog's import-name alias in snapshot._package_available.
    return canonicalize_name("scikit-learn" if name == "sklearn" else name, validate=True)


def _declared_extras(project: dict[str, Any]) -> dict[str, list[str]]:
    """Index direct declarations; nested extra combinations belong to the lock resolver."""
    result: dict[str, list[str]] = defaultdict(list)
    for name, dependencies in project["optional-dependencies"].items():
        for dependency in dependencies:
            requirement = Requirement(dependency)
            if requirement.marker is None or requirement.marker.evaluate({"extra": name}):
                result[canonicalize_name(requirement.name)].append(name)
    return result


def _imports(source: bytes) -> tuple[set[str], set[str]]:
    """Separate direct module imports from potential imports elsewhere in the file."""
    tree = ast.parse(source)
    immediate: set[str] = set()
    nested: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            targets = [node.module]
        else:
            continue
        for name in targets:
            package = name.partition(".")[0]
            if package != "polisyos" and package not in sys.stdlib_module_names:
                (immediate if node in tree.body else nested).add(package)
    return immediate, nested - immediate


def _registry_rows(
    registry: MethodRegistry,
    report: FoundryExtensionRegistryReport,
    profile: DependencyProfileDiscriminant,
) -> tuple[list[MethodDependency], dict[str, str], list[str]]:
    manifest = report.discovery_manifest
    if manifest is None:
        raise ValueError("missing discovery manifest")
    names = Counter(report.registry_fqns)
    issues = [*report.discovery_errors, *(str(error) for error in report.errors)]
    if report.duplicates or report.preexisting_method_fqns:
        issues.append("duplicate or preexisting registrations")
    if not names or any(count != 1 for count in names.values()):
        issues.append("empty or duplicate runtime denominator")
    if names != Counter(entry.component_id for entry in manifest.components):
        issues.append("discovery and registered methods differ")
    if report.components_total != len(names) or names != Counter(report.registered):
        issues.append("component registration mismatch")

    sources: dict[str, str] = {}
    imports: dict[str, tuple[set[str], set[str]]] = {}
    installed = packages_distributions()

    def source_hash(module: str) -> str:
        if module not in sources:
            file = inspect.getsourcefile(sys.modules[module])
            if not file:
                raise ValueError(f"unresolved module source: {module}")
            source = measured_read_bytes(Path(file))
            imports[module] = _imports(source)
            sources[module] = hashlib.sha256(source).hexdigest()
        return sources[module]

    # Hash loaded registration owners, not a directory listing used as a method count.
    loaders = {target.partition(":")[0] for target in manifest.builtin_loaders}
    loaders.update(
        {
            ensure_all_methods_registered.__module__,
            type(report).__module__,
            type(registry).__module__,
            runtime_stack_for.__module__,
        }
    )
    loaders.update(ep.value.partition(":")[0] for ep in manifest.entry_points)
    loaders.update(
        name
        for name in tuple(sys.modules)
        if name.startswith("polisyos.foundry.methods.catalog.") and name.endswith("._registry_boot")
    )
    for module in sorted(loaders):
        try:
            source_hash(module)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            issues.append(f"registration source {module}: {type(exc).__name__}")

    locked = {row.name: row.version for row in profile.resolved_distributions}
    versions: dict[str, str | None] = {}
    rows: list[MethodDependency] = []
    with registry.snapshot_scope() as snapshot:
        entries = sorted(snapshot.entries(), key=lambda entry: entry.fqn)
        if Counter(item.fqn for item in entries) != names:
            issues.append("registry membership changed after discovery")
        if not report.matches_snapshot(snapshot):
            issues.append("registered content changed after discovery")
        for entry in entries:
            target = digest = error = worker = limitation = None
            stack: tuple[str, ...] = ()
            declared = required = tuple(sorted(entry.metadata.required_deps))
            module_required: set[str] = set()
            unresolved: set[str] = set()
            nested: set[str] = set()
            optional = tuple(sorted(entry.metadata.optional_deps))
            try:
                implementation = registry.get(entry.fqn)
                if not callable(implementation):
                    raise ValueError("not callable")
                actual = implementation.__module__, implementation.__qualname__
                if entry.persistable_import_target and actual != entry.persistable_import_target:
                    raise ValueError("callable differs from registration")
                target = ":".join(actual)
                digest = source_hash(actual[0])
                stack = runtime_stack_for(implementation)
                worker = getattr(implementation, "default_worker_profile", None)
                limitation = getattr(implementation, "default_profile_limitation", None)
                direct, nested = imports[actual[0]]
                for package in direct:
                    owners = {_distribution(owner) for owner in installed.get(package, ())}
                    if len(owners) == 1:
                        module_required.update(owners)
                    else:
                        unresolved.add(package)
                required = tuple(
                    sorted({_distribution(name) for name in declared} | module_required)
                )
                optional = tuple(sorted({_distribution(name) for name in optional}))
            except Exception as exc:
                # Keep the failed registration in the denominator, including lazy imports.
                error = f"{type(exc).__name__}: {exc}"[:300]
                issues.append(f"{entry.fqn}: {error}")
            for name in (*required, *optional):
                if name not in versions:
                    versions[name] = safe_version(name)
            rows.append(
                MethodDependency(
                    fqn=entry.fqn,
                    implementation=target,
                    source_sha256=digest,
                    backend=entry.signature.execution_backend.value,
                    input_slots=tuple(
                        (slot.name, slot.slot_type.value, slot.contract_id, slot.contract_owner)
                        for slot in sorted(entry.signature.input_slots, key=lambda item: item.name)
                    ),
                    parameter_names=tuple(sorted(item.name for item in entry.signature.parameters)),
                    default_worker_profile=worker,
                    default_profile_limitation=limitation,
                    declared_required=declared,
                    module_required=tuple(sorted(module_required)),
                    unresolved_module_imports=tuple(sorted(unresolved)),
                    conditional_or_nested_imports=tuple(sorted(nested)),
                    required=required,
                    optional=optional,
                    runtime_stack=stack,
                    profile_id=profile.profile_id,
                    outside_profile=tuple(sorted(set(required).difference(locked))),
                    missing_required=tuple(name for name in required if not versions[name]),
                    version_mismatch=tuple(
                        name
                        for name in required
                        if versions[name] and name in locked and versions[name] != locked[name]
                    ),
                    overlapping_roles=tuple(sorted(set(required).intersection(optional))),
                    missing_optional=tuple(name for name in optional if not versions[name]),
                    error=error,
                )
            )
        if not report.matches_snapshot(registry.snapshot()):
            issues.append("registered content changed during resolution")
    return rows, sources, issues


def inventory(
    root: Path,
    purpose: str,
    source_freeze: str,
    *,
    compare: Path | None = None,
    application: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Measure one installed registry, optionally checking a prior inventory.

    Args:
        root: Product root containing the profile owners.
        purpose: Selected purpose in the existing authority registry.
        source_freeze: Checkout commit, checked by the command owner.
        compare: Optional saved JSON output of this command.
        application: Observe the local CPU application extra under a separate diagnostic ID.

    Returns:
        Exit code and a local, non-authoritative inventory including its read boundary.
    """
    quality = root / "architecture/production_quality"
    output: dict[str, Any] = {
        "decision_role": "ambient_non_decisive",
        "authority_admission": "forbidden",
        "unresolved_by_construction": [
            "Optional backend dispatch, transitive and dynamic imports and method execution",
            "Nested imports are module-wide leads and may belong to a different execution branch",
            "Import ownership uses ambient distribution metadata, outside explicit file reads",
            "Clean release installation, platform support, production inputs and use rights",
            "Source bytes not bound by the reported discovery manifest",
        ],
    }
    issues: list[str] = []
    with measure_file_reads(root) as reads, redirect_stdout(sys.stderr):
        try:
            registry_bytes = measured_read_bytes(
                quality / "method_catalog_dependency_profiles.toml"
            )
            authority_bytes = measured_read_bytes(
                quality / "method_catalog_dependency_authority.toml"
            )
            project = measured_read_bytes(root / "pyproject.toml")
            lock = measured_read_bytes(root / "uv.lock")
            declaration = resolve_profile_declaration_for_purpose(
                decode_dependency_profile_registry_toml(registry_bytes),
                authority_registry_bytes=authority_bytes,
                authority_purpose=purpose,
            )
            owner_id = declaration.profile_id
            if application:
                # Never substitute this local selection for the owner-authorized N8 profile.
                declaration = declaration.model_copy(
                    update={"profile_id": "local-method-catalog-cpu", "extras": ("method-catalog",)}
                )
            env = {**default_environment(), "extra": ""}
            selected = resolve_dependency_discriminant(
                declaration,
                pyproject_bytes=project,
                lockfile_bytes=lock,
                marker_environment=env,
            )
            if not isinstance(selected, DependencyProfileDiscriminant):
                output["profile_error"] = selected.model_dump(mode="json")
                raise ValueError("profile inputs do not match the owner")
            base = resolve_dependency_discriminant(
                declaration.model_copy(update={"extras": ()}),
                pyproject_bytes=project,
                lockfile_bytes=lock,
                marker_environment=env,
            )
            if not isinstance(base, DependencyProfileDiscriminant):
                raise ValueError("base lock selection unavailable")
            baseline = {row.name for row in base.resolved_distributions}
            extras = _declared_extras(tomllib.loads(project.decode())["project"])
            with registry_scope() as registry:
                report = ensure_all_methods_registered(registry)
                rows, sources, issues = _registry_rows(registry, report, selected)
            output["discovery_bound"] = bool(
                report.discovery_manifest and report.discovery_manifest.is_bound
            )
            output["unbound_discovery_inputs"] = (
                list(report.discovery_manifest.unbound_inputs) if report.discovery_manifest else []
            )
            pins = {row.name: row.version for row in selected.resolved_distributions}
            dependencies = sorted({dep for row in rows for dep in (*row.required, *row.optional)})
            body = {
                "schema_version": "polisyos.foundry.method-dependencies.v2",
                "source_profile_id": owner_id,
                "input_slot_fields": ("name", "type", "contract_id", "contract_owner"),
                "selection": "local_cpu_application" if application else "owner_profile",
                "source_freeze": source_freeze,
                "purpose": "local_application_inventory" if application else purpose,
                "source_purpose": purpose,
                "profile_id": selected.profile_id,
                "profile_ref": selected.discriminant_ref.value,
                "selected_extras": selected.extras,
                "markers": selected.marker_environment,
                "python": sys.version.split()[0],
                "pyproject_sha256": declaration.pyproject_ref.value,
                "uv_lock_sha256": declaration.lockfile_ref.value,
                "discovery": report.discovery_manifest.as_dict()
                if report.discovery_manifest
                else None,
                "registry_sha256": report.registry_binding_sha256,
                "registration_and_implementation_sources": sources,
                "denominator": sorted(report.registry_fqns),
                "methods": [asdict(row) for row in rows],
                "dependencies": {
                    name: {
                        "in_base_lock": name in baseline,
                        "selected_version": pins.get(name),
                        "installed_version": safe_version(name),
                        "direct_extras": sorted(extras.get(name, ())),
                    }
                    for name in dependencies
                },
            }
            if application:
                body["resolved_distributions"] = pins
                for row in rows:
                    if row.outside_profile or row.unresolved_module_imports:
                        issues.append(f"{row.fqn}: incomplete application dependency coverage")
            output["inventory"] = body
            if compare is not None:
                previous = json.loads(measured_read_bytes(compare))
                if (
                    not isinstance(previous, dict)
                    or previous.get("status") != "observed"
                    or json.dumps(previous.get("inventory"), sort_keys=True)
                    != json.dumps(body, sort_keys=True)
                ):
                    issues.append("saved inventory differs from live discovery or profile")
            output["status"] = "rejected" if issues else "observed"
        except (KeyError, TypeError, ValueError, OSError, ImportError, RuntimeError) as exc:
            issues.append(f"{type(exc).__name__}: {exc}"[:500])
            output["status"] = "unrun"
        output["measurement"] = reads.snapshot(complete_verdict=output["status"] != "unrun")
    output["issues"] = issues
    return int(bool(issues)), output
