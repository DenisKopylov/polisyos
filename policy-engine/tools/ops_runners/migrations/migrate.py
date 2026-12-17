#!/usr/bin/env python3
"""Migrate schema artifacts or check the offline environment and release prerequisites."""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tools.lib.fs import atomic_write_text
from tools.lib.imports import ensure_repo_import_roots
from tools.ops_runners.migrations.contracts import (
    OwnerMigrationRoute,
    resolve_contract_root,
    resolve_helper_implementation,
    resolve_owner_route_implementation,
    validate_migration_binding,
    versioned_target,
)

if TYPE_CHECKING:
    from polisyos.data_forge.kernel.schemas.migrations import SchemaMigrationRegistry
    from tools.ops_runners.migrations.contracts import HelperBinding


def _resolve_migration_roots(module_path: str | Path) -> tuple[Path, Path]:
    """Resolve contract roots without adding a checkout to an installed runner."""
    module_file = Path(module_path).resolve()
    root = resolve_contract_root(module_path=module_file)
    if module_file == (root / "tools/ops_runners/migrations/migrate.py").resolve():
        ensure_repo_import_roots(module_file)
    return root, root / "src"


REPO_ROOT, SRC_ROOT = _resolve_migration_roots(__file__)

try:
    import yaml  # type: ignore
except ImportError:
    yaml = None

from polisyos.common.migrations import (
    migrate_artifact as migrate_common_artifact,
)
from polisyos.ir.migrations import POLICY_IR_CURRENT_VERSION, validate_policy_ir_versions


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate object keys instead of accepting the parser's last value."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate mapping key {key!r}")
        result[key] = value
    return result


def _load_yaml_without_duplicates(raw: str) -> Any:
    """Parse YAML mappings while rejecting duplicate keys, including aliases."""
    if yaml is None:
        raise RuntimeError("PyYAML is not installed; only JSON is supported.")

    class UniqueKeySafeLoader(yaml.SafeLoader):
        pass

    def construct_unique_mapping(loader: Any, node: Any, deep: bool = False) -> dict[Any, Any]:
        loader.flatten_mapping(node)
        result: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in result:
                raise ValueError(f"duplicate mapping key {key!r}")
            result[key] = loader.construct_object(value_node, deep=deep)
        return result

    UniqueKeySafeLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, construct_unique_mapping
    )
    return yaml.load(raw, Loader=UniqueKeySafeLoader)


def _decode(path: Path, raw_bytes: bytes) -> tuple[dict[str, Any], str]:
    raw = raw_bytes.decode("utf-8")
    if path.suffix.lower() in {".yaml", ".yml"}:
        payload = _load_yaml_without_duplicates(raw)
        fmt = "yaml"
    else:
        payload = json.loads(raw, object_pairs_hook=_unique_json_object)
        fmt = "json"
    if not isinstance(payload, dict):
        raise ValueError(f"migration input must be a JSON/YAML object: {path}")
    # The CAS and the replay checker must see the same JSON tree as the decoder.
    if json.loads(json.dumps(payload, allow_nan=False)) != payload:
        raise ValueError("migration document contains non-JSON keys or values")
    return payload, fmt


def _load(path: Path) -> tuple[dict[str, Any], str]:
    return _decode(path, path.read_bytes())


def _dump(path: Path, data: dict[str, Any], fmt: str) -> None:
    if not isinstance(data, dict):
        raise TypeError("migration output must be a JSON/YAML object")
    if fmt == "yaml":
        if yaml is None:
            raise RuntimeError("PyYAML is not installed; only JSON is supported.")
        atomic_write_text(path, yaml.safe_dump(data, sort_keys=False))
        return
    atomic_write_text(path, json.dumps(data, ensure_ascii=True, indent=2) + "\n")


def _contract_error_context(artifact: str, data: dict[str, Any], target: str | None) -> str:
    """Describe the artifact and source/target when its route contract is invalid."""
    source = data.get("schema_version", "<no declared schema version>")
    destination = target if target is not None else "<declared route>"
    return f"{artifact} migration: source version {source!r} -> target version {destination!r}"


def _declared_target(binding: Any) -> str:
    """Return the sole declared target version, or a label requiring explicit selection."""
    targets = {target for _, target in binding.version_pairs}
    if len(targets) == 1:
        return next(iter(targets))
    return "<required --to>"


def _validate_versioned_output(
    artifact: str,
    data: dict[str, Any],
    migrated: object,
    *,
    version_field: str,
    target: str,
) -> dict[str, Any]:
    """Reject an invalid converter output before replacing the destination."""
    if not isinstance(migrated, dict):
        raise TypeError("migration output must be a JSON/YAML object")
    observed = migrated.get(version_field)
    if observed != target:
        source = data.get(version_field, "<missing>")
        raise ValueError(
            f"{artifact} migration incompatible: source version {source!r} -> "
            f"target version {target!r}: converter returned {version_field}={observed!r}"
        )
    if artifact == "dataset_manifest" and target == "1.0":
        draft_aliases = sorted({"datasetName", "rawHash"}.intersection(migrated))
        if draft_aliases:
            source = data.get(version_field, "<missing>")
            raise ValueError(
                f"dataset_manifest migration incompatible: source version {source!r} -> "
                f"target version {target!r}: converter output retains draft aliases "
                f"{draft_aliases!r}"
            )
    return migrated


def _assert_distinct_input_output(input_path: Path, output_path: Path) -> None:
    """Refuse identical, symlinked, or hard-linked migration source/destination files."""
    try:
        source = input_path.resolve(strict=True)
        destination = output_path.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ValueError("cannot safely resolve migration input and output paths") from exc
    if source == destination:
        raise ValueError("migration input and output must be separate files")
    try:
        if input_path.samefile(output_path):
            raise ValueError("migration input and output must be separate files")
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise ValueError("cannot verify migration input and output file identity") from exc


def main(
    argv: Sequence[str] | None = None, *, graph_registry: SchemaMigrationRegistry | None = None
) -> int:
    """Run a registered offline conversion or check its prerequisites."""
    parser = argparse.ArgumentParser(description="Migrate schema artifacts to target version.")
    parser.add_argument(
        "artifact",
        choices=[
            "policy_ir",
            "dataset_manifest",
            "run_manifest",
            "record_session",
            "data_forge_schema_graph",
            "duckdb_to_postgresql",
        ],
    )
    parser.add_argument("input", type=Path, nargs="?")
    parser.add_argument("output", type=Path, nargs="?")
    parser.add_argument("--to", dest="target_version")
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument(
        "--check-environment",
        action="store_true",
        help="check the locked offline migration environment without opening input or output",
    )
    checks.add_argument(
        "--require-promotion-ready",
        action="store_true",
        help="check required release evidence without reading or writing artifact data",
    )
    generation = parser.add_argument_group("isolated, inactive generation")
    generation.add_argument(
        "--generation", type=Path, help="new directory, or the same directory to verify or resume"
    )
    generation.add_argument(
        "--dry-run", action="store_true", help="validate and print the plan without writing"
    )
    generation.add_argument(
        "--expected-plan", help="sha256:... returned by --dry-run; required to write"
    )
    generation.add_argument(
        "--source-cas",
        type=Path,
        help="read a selected v1 record_session from this existing CAS; input is its JSON ArtifactRef",
    )
    generation.add_argument("--actor")
    generation.add_argument("--tenant-id")
    generation.add_argument("--event-time", help="original event time with UTC offset")
    generation.add_argument("--record-time", help="migration record time with UTC offset")
    generation.add_argument(
        "--expected-database", help="separate PostgreSQL database for this generation"
    )
    generation.add_argument(
        "--pg-dsn-env", help="environment variable containing the migration DSN"
    )
    generation.add_argument("--batch-size", type=int)
    args = parser.parse_args(argv)
    scoped = any(
        (
            args.generation is not None,
            args.dry_run,
            *(
                v is not None
                for v in (
                    args.expected_plan,
                    args.source_cas,
                    args.actor,
                    args.tenant_id,
                    args.event_time,
                    args.record_time,
                    args.expected_database,
                    args.pg_dsn_env,
                    args.batch_size,
                )
            ),
        )
    )
    if scoped:
        if (
            args.check_environment
            or args.require_promotion_ready
            or args.input is None
            or args.output is not None
            or args.generation is None
        ):
            parser.error(
                "generation mode requires input and --generation only, without output or checks"
            )
        if not args.dry_run and not args.expected_plan:
            parser.error("apply requires --expected-plan from the dry run")
        if args.source_cas is not None and args.artifact != "record_session":
            parser.error("--source-cas requires record_session")
        if args.artifact != "duckdb_to_postgresql" and any(
            v is not None for v in (args.expected_database, args.pg_dsn_env, args.batch_size)
        ):
            parser.error("database options require duckdb_to_postgresql")
        from tools.ops_runners.migrations.generation import run_generation

        report = run_generation(
            args,
            root=REPO_ROOT,
            decode=_decode,
            convert=lambda data: _convert(args, data, graph_registry),
        )
        print(json.dumps(report, sort_keys=True, allow_nan=False))
        return 0

    if args.check_environment:
        if args.input is not None or args.output is not None or args.target_version is not None:
            parser.error("--check-environment accepts no input, output, or --to")
        from tools.ops_runners.migrations.environment import inspect_migration_environment

        validate_migration_binding(args.artifact, REPO_ROOT)
        print(inspect_migration_environment(REPO_ROOT).model_dump_json())
        return 0
    if args.require_promotion_ready:
        if args.input is not None or args.output is not None or args.target_version is not None:
            parser.error("--require-promotion-ready accepts no input, output, or --to")
        validate_migration_binding(args.artifact, REPO_ROOT, require_promotion_ready=True)
        return 0
    if args.artifact not in {"policy_ir", "dataset_manifest", "run_manifest"}:
        parser.error("this owner requires a verified --generation")
    if args.input is None or args.output is None:
        parser.error("input and output are required unless --require-promotion-ready is used")
    _assert_distinct_input_output(args.input, args.output)

    data, fmt = _load(args.input)
    _, migrated, _ = _convert(args, data, graph_registry)
    _dump(args.output, migrated, fmt)
    return 0


def _convert(
    args: argparse.Namespace,
    data: dict[str, Any],
    graph_registry: SchemaMigrationRegistry | None,
) -> tuple[HelperBinding | OwnerMigrationRoute, dict[str, Any], tuple[str, ...]]:
    """Dispatch exactly one owner; production edges are never installed per invocation."""
    try:
        binding = validate_migration_binding(args.artifact, REPO_ROOT)
    except ValueError as exc:
        state = (
            "ambiguous" if "ambiguous" in str(exc) or "exactly one" in str(exc) else "incompatible"
        )
        raise ValueError(
            f"{_contract_error_context(args.artifact, data, args.target_version)} {state}: {exc}"
        ) from exc

    if args.artifact == "record_session":
        if ("1.0", "2.0") not in binding.version_pairs or args.target_version not in (None, "2.0"):
            raise ValueError("record_session requires its registered 1.0 to 2.0 route")
        # The selected artifact declares the schema. The converter checks every v1 fixture.
        if not isinstance(binding, OwnerMigrationRoute):
            raise ValueError("record_session owner missing")
        converter = resolve_owner_route_implementation(binding)
        session = converter(data)
        from polisyos.fabric.data_plane.replay_store import RecordSession

        if not isinstance(session, RecordSession):
            raise TypeError("record_session converter did not produce a RecordSession")
        return binding, session.to_dict(), ()

    if args.artifact == "data_forge_schema_graph":
        if not args.target_version:
            raise ValueError("data_forge requires an explicit --to")
        from tools.ops_runners.migrations.data_forge import prepare_graph

        graph = prepare_graph(data, target_version=args.target_version, registry=graph_registry)
        return binding, graph.output, graph.steps

    if isinstance(binding, OwnerMigrationRoute):
        raise ValueError("owner route is not executable")
    if binding.route_kind == "versioned" and args.artifact in {"policy_ir", "dataset_manifest"}:
        declared_target = args.target_version or _declared_target(binding)
        source_version = data.get("schema_version", "<missing>")
        if binding.source_version_field != "schema_version":
            raise ValueError(
                f"{args.artifact} migration incompatible: source version {source_version!r} -> "
                f"target version {declared_target!r}: registered source field "
                f"{binding.source_version_field!r} disagrees with selected owner's 'schema_version'"
            )
        try:
            target = versioned_target(binding, data, args.target_version)
        except ValueError as route_error:
            if args.artifact == "policy_ir":
                try:
                    validate_policy_ir_versions(data, args.target_version)
                except ValueError as reason:
                    raise ValueError(f"{route_error}. {reason}") from reason
            raise
        if args.artifact == "policy_ir":
            if target != POLICY_IR_CURRENT_VERSION:
                raise ValueError(
                    f"policy_ir migration incompatible: source version {source_version!r} -> "
                    f"target version {target!r}: route target is not the current IR version"
                )
            implementation = resolve_helper_implementation(binding)
            migrated = implementation(data, target)
        else:
            from polisyos.fabric.identity.migrations import MANIFEST_CURRENT_VERSION

            if target != MANIFEST_CURRENT_VERSION:
                raise ValueError(
                    f"dataset_manifest migration incompatible: source version {source_version!r} -> "
                    f"target version {target!r}: route target is not the current manifest version"
                )
            if data.get("schema_version") == MANIFEST_CURRENT_VERSION:
                draft_aliases = sorted({"datasetName", "rawHash"}.intersection(data))
                if draft_aliases:
                    raise ValueError(
                        f"dataset_manifest migration incompatible: source version "
                        f"{source_version!r} -> target version {target!r}: current-version "
                        f"identity contains draft aliases {draft_aliases!r}"
                    )
            implementation = resolve_helper_implementation(binding)
            migrated = migrate_common_artifact(
                data,
                args.artifact,
                target,
                selected_edges={"0.9": ("1.0", implementation)},
            )
        output_data = _validate_versioned_output(
            args.artifact,
            data,
            migrated,
            version_field=binding.source_version_field,
            target=target,
        )
        return binding, output_data, ()

    if binding.route_kind == "path_only" and args.artifact == "run_manifest":
        if args.target_version is not None:
            raise ValueError(
                f"run_manifest migration incompatible: source version <path-only> -> "
                f"target version {args.target_version!r}: route does not declare schema conversion"
            )
        implementation = resolve_helper_implementation(binding)
        migrated = implementation(data, manifest_path=args.input, target_version=None)
        if not isinstance(migrated, dict):
            raise TypeError("migration output must be a JSON/YAML object")
        if "schema_version" in data and migrated.get("schema_version") != data["schema_version"]:
            raise ValueError(
                "run_manifest path-only migration changed schema_version; "
                "no version conversion is registered"
            )
        return binding, migrated, ()

    raise ValueError(
        f"{args.artifact} migration incompatible: unsupported route_kind "
        f"{binding.route_kind!r} for this CLI"
    )


if __name__ == "__main__":
    raise SystemExit(main())
