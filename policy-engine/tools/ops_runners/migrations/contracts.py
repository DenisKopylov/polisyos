"""Executable owner and route checks for operational migrations."""

from __future__ import annotations

import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from types import MappingProxyType
from typing import Any

from tools.lib.imports import repo_root_from

CONTRACT_PATH = Path("ops/migrations/migration-contracts.toml")
_REQUIRED_CLASSES = frozenset({"db", "runtime_state", "api_schemas", "ir"})
_REQUIRED_BINDINGS = frozenset(
    {"policy_ir", "dataset_manifest", "run_manifest", "duckdb_to_postgresql"}
)
_REQUIRED_OWNER_ROUTES = frozenset({"record_session", "data_forge_schema_graph"})
_OWNER_ROUTE_EXPECTATIONS = MappingProxyType(
    {
        "record_session": (
            "team-fabric",
            "owner_rule",
            "polisyos.fabric.data_plane.record_session_migration.migrate_record_session_1_to_2",
            "selected_manifest.artifact_schema.version",
            (("1.0", "2.0"),),
            "owner_migration_function",
        ),
        "data_forge_schema_graph": (
            "team-data-forge",
            "per_call_graph",
            "polisyos.data_forge.kernel.schemas.migrations.SchemaMigrationRegistry",
            "payload.schema_version",
            (),
            "trusted_application_instance",
        ),
    }
)
_REQUIRED_PROMOTION_EVIDENCE = frozenset(
    {
        "source_provenance",
        "database_sequence_precondition",
        "deterministic_transform",
        "content_bound_receipt",
        "verified_copy",
        "dry_run",
        "reconciliation",
        "idempotent_repeat",
        "recovery",
        "restore",
    }
)


def _workspace_layout(root: Path) -> bool:
    return (root / "pyproject.toml").is_file() and all(
        (root / name).is_dir() for name in ("tools", "src")
    )


def resolve_contract_root(
    repo_root: Path | None = None, *, module_path: str | Path | None = None
) -> Path:
    """Find the contract workspace from source ancestry or installed runner CWD.

    An explicitly supplied root must itself have the expected layout. This is
    layout discovery, not authentication of the workspace or installed code.
    """
    if repo_root is not None:
        root = Path(repo_root).expanduser().resolve()
        if not _workspace_layout(root):
            raise ValueError(f"Invalid migration workspace layout: {root}")
        return root

    for start in (Path(module_path or __file__), Path.cwd()):
        try:
            root = repo_root_from(start)
        except ValueError:
            continue
        if _workspace_layout(root):
            return root
    raise ValueError("No existing migration workspace could be resolved")


@dataclass(frozen=True)
class HelperBinding:
    """Binding between an operator artifact, its owner, and one route."""

    artifact: str
    cli: str
    migration_class: str
    implementation: str
    contract_path: str
    release_gate: str
    owner: str
    version_owner: str
    route_kind: str
    deterministic: bool
    source_version_field: str | None
    version_pairs: tuple[tuple[str, str], ...]
    source_system: str | None
    target_system: str | None
    sequence_ref: str | None
    sequence_role: str | None


@dataclass(frozen=True)
class OwnerMigrationRoute:
    """Owner-resolved route that is intentionally separate from helper CLI bindings."""

    artifact: str
    owner: str
    version_owner: str
    route_kind: str
    implementation: str
    version_source: str
    version_pairs: tuple[tuple[str, str], ...]
    registry_scope: str
    default_registered_edges: tuple[str, ...]


@dataclass(frozen=True)
class PromotionDecision:
    """Readiness result for the evidence required before migration promotion."""

    status: str
    blockers: tuple[str, ...]


@dataclass(frozen=True)
class RouteDecision:
    """Decision for one declared source and target version pair."""

    status: str
    source_version: str | None
    target_version: str | None
    reason: str | None = None


def load_contract(repo_root: Path | None = None) -> dict[str, Any]:
    """Load the operational migration contract."""
    root = resolve_contract_root(repo_root)
    path = root / CONTRACT_PATH
    if not path.exists():
        raise FileNotFoundError(f"missing migration contract: {path}")
    return tomllib.loads(path.read_text(encoding="utf-8"))


def helper_binding_for(artifact: str, repo_root: Path | None = None) -> HelperBinding:
    """Return the declared helper binding for an artifact."""
    return _binding_from_contract(artifact, load_contract(repo_root))


def _required_text(raw: Mapping[str, Any], key: str, *, label: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} requires a non-empty {key}")
    return value


def _binding_from_contract(artifact: str, contract: dict[str, Any]) -> HelperBinding:
    raw_bindings = contract.get("helper_binding")
    if not isinstance(raw_bindings, list):
        raise ValueError("migration contract requires helper_binding records")
    matches = [
        raw for raw in raw_bindings if isinstance(raw, dict) and raw.get("artifact") == artifact
    ]
    if len(matches) != 1:
        raise ValueError(f"expected exactly one helper_binding for migration artifact: {artifact}")
    raw = matches[0]
    label = f"helper_binding for {artifact!r}"
    pairs_raw = raw.get("version_pairs", [])
    if not isinstance(pairs_raw, list):
        raise ValueError(f"{label} version_pairs must be a list")
    pairs: list[tuple[str, str]] = []
    for pair in pairs_raw:
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or any(not isinstance(value, str) or not value.strip() for value in pair)
        ):
            raise ValueError(f"{label} version_pairs must contain source/target string pairs")
        pairs.append((pair[0], pair[1]))
    source_field = raw.get("source_version_field")
    if source_field is not None and (not isinstance(source_field, str) or not source_field.strip()):
        raise ValueError(f"{label} source_version_field must be a non-empty string")
    deterministic = raw.get("deterministic")
    if not isinstance(deterministic, bool):
        raise ValueError(f"{label} requires an explicit deterministic boolean")
    optional_text: dict[str, str | None] = {}
    for key in ("source_system", "target_system", "sequence_ref", "sequence_role"):
        value = raw.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{label} {key} must be a non-empty string when supplied")
        optional_text[key] = value
    return HelperBinding(
        artifact=_required_text(raw, "artifact", label=label),
        cli=_required_text(raw, "cli", label=label),
        migration_class=_required_text(raw, "migration_class", label=label),
        implementation=_required_text(raw, "implementation", label=label),
        contract_path=_required_text(raw, "contract_path", label=label),
        release_gate=_required_text(raw, "release_gate", label=label),
        owner=_required_text(raw, "owner", label=label),
        version_owner=_required_text(raw, "version_owner", label=label),
        route_kind=_required_text(raw, "route_kind", label=label),
        deterministic=deterministic,
        source_version_field=source_field,
        version_pairs=tuple(pairs),
        source_system=optional_text["source_system"],
        target_system=optional_text["target_system"],
        sequence_ref=optional_text["sequence_ref"],
        sequence_role=optional_text["sequence_role"],
    )


def _owner_route_from_contract(artifact: str, contract: dict[str, Any]) -> OwnerMigrationRoute:
    raw_routes = contract.get("owner_route")
    if not isinstance(raw_routes, list):
        raise ValueError("migration contract requires owner_route records")
    matches = [
        raw for raw in raw_routes if isinstance(raw, dict) and raw.get("artifact") == artifact
    ]
    if len(matches) != 1:
        raise ValueError(f"expected exactly one owner_route for migration artifact: {artifact}")
    raw = matches[0]
    label = f"owner_route for {artifact!r}"
    allowed_fields = {
        "artifact",
        "owner",
        "version_owner",
        "route_kind",
        "implementation",
        "version_source",
        "version_pairs",
        "registry_scope",
        "default_registered_edges",
    }
    if set(raw) != allowed_fields:
        raise ValueError(f"{label} has missing or unsupported fields")
    pairs_raw = raw.get("version_pairs", [])
    if not isinstance(pairs_raw, list):
        raise ValueError(f"{label} version_pairs must be a list")
    pairs: list[tuple[str, str]] = []
    for pair in pairs_raw:
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or any(not isinstance(value, str) or not value.strip() for value in pair)
        ):
            raise ValueError(f"{label} version_pairs must contain source/target string pairs")
        pairs.append((pair[0], pair[1]))
    edges = raw.get("default_registered_edges", [])
    if not isinstance(edges, list) or any(not isinstance(value, str) for value in edges):
        raise ValueError(f"{label} default_registered_edges must be a string list")
    return OwnerMigrationRoute(
        artifact=_required_text(raw, "artifact", label=label),
        owner=_required_text(raw, "owner", label=label),
        version_owner=_required_text(raw, "version_owner", label=label),
        route_kind=_required_text(raw, "route_kind", label=label),
        implementation=_required_text(raw, "implementation", label=label),
        version_source=_required_text(raw, "version_source", label=label),
        version_pairs=tuple(pairs),
        registry_scope=_required_text(raw, "registry_scope", label=label),
        default_registered_edges=tuple(edges),
    )


def _validate_owner_route(route: OwnerMigrationRoute) -> None:
    expected = _OWNER_ROUTE_EXPECTATIONS.get(route.artifact)
    if expected is None:
        raise ValueError(f"owner route is not allowlisted: {route.artifact!r}")
    owner, route_kind, implementation, version_source, version_pairs, registry_scope = expected
    if route.owner != owner or route.version_owner != owner:
        raise ValueError(f"{route.artifact} owner/version owner does not match its owner")
    if (
        route.route_kind != route_kind
        or route.implementation != implementation
        or route.version_source != version_source
        or route.version_pairs != version_pairs
        or route.registry_scope != registry_scope
    ):
        raise ValueError(f"{route.artifact} owner route differs from its registered contract")
    if route.default_registered_edges:
        raise ValueError(f"{route.artifact} must not declare default migration edges")


def owner_route_for(artifact: str, repo_root: Path | None = None) -> OwnerMigrationRoute:
    """Return one fixed, owner-resolved route outside the helper CLI registry."""
    contract = load_contract(repo_root)
    raw_routes = contract.get("owner_route")
    if not isinstance(raw_routes, list):
        raise ValueError("migration contract requires owner_route records")
    artifacts = [raw.get("artifact") for raw in raw_routes if isinstance(raw, dict)]
    if (
        len(artifacts) != len(raw_routes)
        or set(artifacts) != _REQUIRED_OWNER_ROUTES
        or len(artifacts) != len(_REQUIRED_OWNER_ROUTES)
    ):
        raise ValueError("owner route census is incomplete or ambiguous")
    route = _owner_route_from_contract(artifact, contract)
    _validate_owner_route(route)
    return route


def resolve_owner_route_implementation(route: OwnerMigrationRoute) -> Any:
    """Resolve only a route already matched to a fixed owner identity."""
    _validate_owner_route(route)
    module_name, separator, attribute_name = route.implementation.rpartition(".")
    if not separator or not module_name or not attribute_name:
        raise ValueError(f"Invalid owner migration implementation: {route.implementation!r}")
    try:
        implementation = getattr(import_module(module_name), attribute_name)
    except (ImportError, AttributeError) as exc:
        raise ValueError(
            f"Cannot resolve owner migration implementation {route.implementation!r}"
        ) from exc
    if route.artifact == "record_session" and not callable(implementation):
        raise ValueError("record_session migration implementation is not callable")
    if route.artifact == "data_forge_schema_graph" and not isinstance(implementation, type):
        raise ValueError("Data Forge schema registry implementation is not a class")
    return implementation


def _validate_publication_contract(contract: dict[str, Any]) -> dict[str, Any]:
    policy = contract.get("migration_contracts")
    if not isinstance(policy, dict) or policy.get("mode") != "fail_closed":
        raise ValueError("migration contract must declare fail_closed mode")
    _required_text(policy, "owner", label="migration_contracts")
    _required_text(policy, "version_owner", label="migration_contracts")
    required_policy = {
        "runtime_version_policy": "single_published_version",
        "runtime_draft_policy": "reject",
        "runtime_published_legacy_policy": "offline_forward_migrator_before_runtime_update",
        "provenance_gap_policy": "block_promotion",
        "dual_read_write": False,
    }
    for key, expected in required_policy.items():
        if type(policy.get(key)) is not type(expected) or policy[key] != expected:
            raise ValueError(f"migration contract has unsupported publication policy {key!r}")
    classes = contract.get("migration_class")
    if not isinstance(classes, list):
        raise ValueError("migration contract requires migration_class records")
    ids = [item.get("id") for item in classes if isinstance(item, dict)]
    if set(ids) != _REQUIRED_CLASSES or len(ids) != len(_REQUIRED_CLASSES):
        raise ValueError(
            "migration contract must declare exactly one class for each migration plane"
        )
    for item in classes:
        if not isinstance(item, dict):
            raise ValueError("migration_class entries must be objects")
        label = f"migration_class {item.get('id')!r}"
        _required_text(item, "owner", label=label)
        _required_text(item, "version_owner", label=label)
        if item.get("runtime_policy") != "published_current_only":
            raise ValueError(f"{label} is not current-version-only")
        if item.get("draft_policy") != "offline_forward_migrator_only":
            raise ValueError(f"{label} does not reject runtime drafts")
        if item.get("legacy_policy") != "forward_migrator_before_runtime_update":
            raise ValueError(f"{label} allows a runtime legacy fallback")
    required_evidence = policy.get("required_promotion_evidence")
    if (
        not isinstance(required_evidence, list)
        or len(required_evidence) != len(_REQUIRED_PROMOTION_EVIDENCE)
        or set(required_evidence) != _REQUIRED_PROMOTION_EVIDENCE
    ):
        raise ValueError(
            "migration contract promotion evidence requirements are missing or ambiguous"
        )
    if "promotion_evidence" in policy:
        raise ValueError("unverified promotion status flags cannot authorize migration release")
    return policy


def _validate_implementation_owner(binding: HelperBinding) -> None:
    """Require the declared callable or runner module to match its named owner."""
    if binding.owner != binding.version_owner:
        raise ValueError(
            f"{binding.artifact} owner {binding.owner!r} disagrees with version owner "
            f"{binding.version_owner!r}"
        )
    if binding.route_kind == "database_copy":
        module_parts = binding.implementation.split(".")
        if not binding.implementation.startswith("tools.ops_runners.migrations.") or any(
            not part.isidentifier() for part in module_parts
        ):
            raise ValueError(
                f"{binding.artifact} runner module {binding.implementation!r} is outside "
                "registered owner namespace 'tools.ops_runners.migrations.'"
            )
        return
    module_name, separator, attribute_name = binding.implementation.rpartition(".")
    if not separator or not module_name or not attribute_name or not attribute_name.isidentifier():
        raise ValueError(f"{binding.artifact} implementation is not a qualified callable")
    if binding.owner.startswith("team-"):
        namespace = f"polisyos.{binding.owner.removeprefix('team-').replace('-', '_')}."
    else:
        raise ValueError(f"{binding.artifact} owner has no registered module namespace")
    if not module_name.startswith(namespace):
        raise ValueError(
            f"{binding.artifact} implementation {binding.implementation!r} is outside "
            f"registered owner namespace {namespace!r}"
        )


def _validate_route(binding: HelperBinding, contract: dict[str, Any]) -> None:
    """Validate a single declared route without inventing a version discriminator."""
    label = f"migration route for {binding.artifact!r}"
    _validate_implementation_owner(binding)
    if not binding.deterministic:
        raise ValueError(f"{label} must declare deterministic=true")
    if binding.route_kind == "versioned":
        if not binding.source_version_field or not binding.version_pairs:
            raise ValueError(f"{label} requires a source version field and exact version pairs")
        if binding.source_version_field != "schema_version":
            raise ValueError(
                f"{label} source field {binding.source_version_field!r} disagrees with the "
                "selected owner route field 'schema_version'"
            )
        if len(binding.version_pairs) != len(set(binding.version_pairs)):
            raise ValueError(f"{label} has ambiguous duplicate source/target version pairs")
        if any(not source or not target for source, target in binding.version_pairs):
            raise ValueError(f"{label} contains an empty source/target version pair")
        if any(
            value is not None
            for value in (
                binding.source_system,
                binding.target_system,
                binding.sequence_ref,
                binding.sequence_role,
            )
        ):
            raise ValueError(f"{label} mixes versioned and non-versioned route fields")
        return
    if binding.route_kind == "path_only":
        if binding.source_version_field is not None or binding.version_pairs:
            raise ValueError(f"{label} path-only route must not invent a schema version pair")
        if any(
            value is not None
            for value in (
                binding.source_system,
                binding.target_system,
                binding.sequence_ref,
                binding.sequence_role,
            )
        ):
            raise ValueError(f"{label} mixes path-only and database route fields")
        return
    if binding.route_kind == "database_copy":
        if (
            binding.migration_class != "db"
            or binding.sequence_ref != "forward_sequence"
            or binding.sequence_role != "prerequisite_only"
        ):
            raise ValueError(f"{label} must declare the database sequence as a prerequisite only")
        if binding.source_version_field is not None or binding.version_pairs:
            raise ValueError(f"{label} database sequence must not invent numeric versions")
        if binding.source_system != "duckdb" or binding.target_system != "postgresql":
            raise ValueError(f"{label} requires the registered duckdb -> postgresql systems")
        policy = contract["migration_contracts"]
        sequence = policy.get(binding.sequence_ref)
        sequence_root = policy.get("sequence_root")
        if not isinstance(sequence, list) or not sequence or not isinstance(sequence_root, str):
            raise ValueError(f"{label} references a missing database sequence")
        return
    raise ValueError(f"{label} has unsupported route_kind {binding.route_kind!r}")


def _route_structure_blockers(contract: dict[str, Any]) -> tuple[str, ...]:
    """Check helper CLI identities and separate owner-resolved routes."""
    raw_bindings = contract.get("helper_binding")
    if not isinstance(raw_bindings, list):
        return ("helper_binding records are missing",)
    artifacts = [item.get("artifact") for item in raw_bindings if isinstance(item, dict)]
    blockers: list[str] = []
    if set(artifacts) != _REQUIRED_BINDINGS or len(artifacts) != len(_REQUIRED_BINDINGS):
        blockers.append("helper artifact owner/route census is incomplete or ambiguous")
    implementations: set[str] = set()
    for artifact in sorted(_REQUIRED_BINDINGS):
        try:
            binding = _binding_from_contract(artifact, contract)
            _validate_route(binding, contract)
            if binding.implementation in implementations:
                raise ValueError("ambiguous duplicate implementation binding")
            implementations.add(binding.implementation)
            classes = [
                item
                for item in contract.get("migration_class", [])
                if isinstance(item, dict) and item.get("id") == binding.migration_class
            ]
            if len(classes) != 1:
                raise ValueError("binding does not select exactly one migration class")
        except (KeyError, TypeError, ValueError) as exc:
            blockers.append(f"{artifact}: {exc}")
    owner_routes = contract.get("owner_route")
    if not isinstance(owner_routes, list):
        blockers.append("owner_route records are missing")
    else:
        owner_artifacts = [item.get("artifact") for item in owner_routes if isinstance(item, dict)]
        if (
            len(owner_artifacts) != len(owner_routes)
            or set(owner_artifacts) != _REQUIRED_OWNER_ROUTES
            or len(owner_artifacts) != len(_REQUIRED_OWNER_ROUTES)
        ):
            blockers.append("owner migration route census is incomplete or ambiguous")
        for artifact in sorted(_REQUIRED_OWNER_ROUTES):
            try:
                _validate_owner_route(_owner_route_from_contract(artifact, contract))
            except (KeyError, TypeError, ValueError) as exc:
                blockers.append(f"owner route {artifact}: {exc}")
    return tuple(blockers)


def evaluate_promotion_gate(contract: dict[str, Any]) -> PromotionDecision:
    """Block promotion until a per-generation evidence verifier is available."""
    policy = _validate_publication_contract(contract)
    blockers = [
        f"{name}: no bound per-generation verifier is available"
        for name in policy["required_promotion_evidence"]
    ]
    route_blockers = _route_structure_blockers(contract)
    blockers.extend(route_blockers)
    if any("ambiguous" in blocker for blocker in route_blockers):
        status = "ambiguous"
    elif route_blockers:
        status = "incompatible"
    else:
        status = "blocked"
    return PromotionDecision(status=status, blockers=tuple(blockers))


def validate_helper_binding(
    artifact: str,
    repo_root: Path | None = None,
    *,
    expected_implementation: str | None = None,
    expected_route_kind: str | None = None,
    require_promotion_ready: bool = False,
) -> HelperBinding:
    """Fail closed if a helper artifact lacks one owner and an executable route."""
    root = resolve_contract_root(repo_root)
    contract = load_contract(root)
    _validate_publication_contract(contract)
    structure_blockers = _route_structure_blockers(contract)
    if structure_blockers:
        raise ValueError(
            "migration contract has invalid owner routes: " + "; ".join(structure_blockers)
        )
    binding = _binding_from_contract(artifact, contract)
    classes = [
        item
        for item in contract.get("migration_class", [])
        if isinstance(item, dict) and item.get("id") == binding.migration_class
    ]
    if len(classes) != 1:
        raise ValueError(
            f"helper_binding for {artifact!r} requires exactly one migration class "
            f"{binding.migration_class!r}"
        )
    migration_class = classes[0]
    _validate_route(binding, contract)
    if expected_implementation is not None and binding.implementation != expected_implementation:
        raise ValueError(
            f"helper_binding for {artifact!r} selects implementation "
            f"{binding.implementation!r}, expected runner identity {expected_implementation!r}"
        )
    if expected_route_kind is not None and binding.route_kind != expected_route_kind:
        raise ValueError(
            f"helper_binding for {artifact!r} selects route {binding.route_kind!r}, "
            f"expected {expected_route_kind!r}"
        )

    contract_path = (root / binding.contract_path).resolve()
    if not contract_path.is_relative_to(root):
        raise ValueError(f"helper_binding for {artifact!r} escapes the migration workspace")
    if not contract_path.exists():
        raise FileNotFoundError(
            f"helper_binding for {artifact!r} references missing contract path: "
            f"{binding.contract_path}"
        )
    class_path = (root / str(migration_class["target_path"])).resolve()
    if not class_path.is_relative_to(root):
        raise ValueError(f"migration class for {artifact!r} escapes the migration workspace")
    if class_path != contract_path:
        raise ValueError(
            f"helper_binding for {artifact!r} points to {binding.contract_path!r}, "
            f"but migration class {binding.migration_class!r} targets "
            f"{migration_class['target_path']!r}"
        )
    if binding.route_kind == "database_copy":
        policy = contract["migration_contracts"]
        sequence_root = (root / policy["sequence_root"]).resolve()
        if not sequence_root.is_relative_to(root):
            raise ValueError(f"{binding.artifact} database sequence escapes the workspace")
        for item in policy[binding.sequence_ref or ""]:
            if not isinstance(item, str) or not item:
                raise ValueError(f"{binding.artifact} database sequence has an invalid SQL path")
            sequence_path = (sequence_root / item).resolve()
            if not sequence_path.is_relative_to(sequence_root) or not sequence_path.is_file():
                raise ValueError(
                    f"{binding.artifact} database sequence references invalid SQL migration: {item!r}"
                )
    if require_promotion_ready:
        decision = evaluate_promotion_gate(contract)
        if decision.status != "full":
            raise ValueError(
                f"migration promotion gate is {decision.status}: " + ", ".join(decision.blockers)
            )
    return binding


def validate_migration_binding(
    artifact: str,
    repo_root: Path | None = None,
    *,
    require_promotion_ready: bool = False,
) -> HelperBinding | OwnerMigrationRoute:
    """Validate one CLI helper or fixed owner route without merging their registries."""
    if artifact in _REQUIRED_BINDINGS:
        return validate_helper_binding(
            artifact, repo_root, require_promotion_ready=require_promotion_ready
        )
    if artifact not in _REQUIRED_OWNER_ROUTES:
        raise ValueError(f"migration artifact has no registered owner route: {artifact!r}")
    route = owner_route_for(artifact, repo_root)
    if require_promotion_ready:
        contract = load_contract(repo_root)
        decision = evaluate_promotion_gate(contract)
        if decision.status != "full":
            raise ValueError(
                f"migration promotion gate is {decision.status}: " + ", ".join(decision.blockers)
            )
    return route


def decide_versioned_route(
    binding: HelperBinding,
    payload: Mapping[str, Any],
    requested_target: str | None = None,
) -> RouteDecision:
    """Return full, partial, incompatible, or ambiguous for one versioned input."""
    if binding.route_kind != "versioned" or binding.source_version_field is None:
        return RouteDecision("incompatible", None, requested_target, "route is not versioned")
    source = payload.get(binding.source_version_field)
    targets = {target for _, target in binding.version_pairs}
    declared_target = requested_target
    if declared_target is None and len(targets) == 1:
        declared_target = next(iter(targets))
    if source is None or source == "":
        return RouteDecision(
            "partial", None, declared_target, "source version provenance is missing"
        )
    if not isinstance(source, str):
        return RouteDecision(
            "incompatible", repr(source), declared_target, "source version must be a string"
        )
    if requested_target is not None:
        candidates = [
            target
            for start, target in binding.version_pairs
            if start == source and target == requested_target
        ]
    else:
        candidates = [target for start, target in binding.version_pairs if start == source]
    if not candidates:
        return RouteDecision(
            "incompatible",
            source,
            declared_target,
            "no registered owner route for this exact pair",
        )
    if len(candidates) != 1:
        return RouteDecision(
            "ambiguous", source, requested_target, "multiple registered routes match this source"
        )
    return RouteDecision("full", source, candidates[0])


def versioned_target(
    binding: HelperBinding,
    payload: Mapping[str, Any],
    requested_target: str | None = None,
) -> str:
    """Select one exact registered source/target pair or explain the denial."""
    decision = decide_versioned_route(binding, payload, requested_target)
    if decision.status != "full" or decision.target_version is None:
        source = decision.source_version or "<missing>"
        target = decision.target_version or requested_target or "<declared target>"
        raise ValueError(
            f"{binding.artifact} migration {decision.status}: source version {source!r} -> "
            f"target version {target!r}: {decision.reason}"
        )
    return decision.target_version


def resolve_helper_implementation(binding: HelperBinding) -> Callable[..., Any]:
    """Resolve the declared artifact migration implementation to a callable."""
    module_name, separator, attribute_name = binding.implementation.rpartition(".")
    if not separator or not module_name or not attribute_name:
        raise ValueError(f"Invalid migration implementation: {binding.implementation!r}")
    try:
        module = import_module(module_name)
        implementation = getattr(module, attribute_name)
    except (ImportError, AttributeError) as exc:
        raise ValueError(
            f"Cannot resolve migration implementation {binding.implementation!r}"
        ) from exc
    if not callable(implementation):
        raise ValueError(f"Migration implementation is not callable: {binding.implementation!r}")
    return implementation


__all__ = [
    "CONTRACT_PATH",
    "HelperBinding",
    "OwnerMigrationRoute",
    "PromotionDecision",
    "RouteDecision",
    "decide_versioned_route",
    "evaluate_promotion_gate",
    "helper_binding_for",
    "load_contract",
    "owner_route_for",
    "resolve_contract_root",
    "resolve_helper_implementation",
    "resolve_owner_route_implementation",
    "validate_helper_binding",
    "validate_migration_binding",
    "versioned_target",
]
