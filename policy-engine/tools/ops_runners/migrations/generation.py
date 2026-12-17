"""Plan, execute and reconcile an isolated generation without activating it."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime
from importlib.util import find_spec
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS
from polisyos.core.contracts.migration import MigrationEnvironment, MigrationRule
from tools.ops_runners.migrations.contracts import (
    CONTRACT_PATH,
    HelperBinding,
    OwnerMigrationRoute,
    validate_migration_binding,
)
from tools.ops_runners.migrations.environment import inspect_migration_environment

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable

    from polisyos.core.contracts.migration import MigrationReceipt
    from tools.ops_runners.migrations.migrate_duckdb_to_pg import DatabaseCopyPlan

type _Object = dict[str, Any]


def _json(document: _Object) -> bytes:
    return (
        json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode()


def _sha(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _require_file(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"required ordinary file unavailable: {path.name}")
    return path.read_bytes()


def _put_once(path: Path, raw: bytes) -> None:
    """Install a complete file exclusively, reusing only identical retained bytes."""
    if not path.exists():
        with NamedTemporaryFile(dir=path.parent, prefix=".pending-") as pending:
            pending.write(raw)
            pending.flush()
            os.fsync(pending.fileno())
            os.link(pending.name, path)
    if _require_file(path) != raw:
        raise ValueError(f"generation content changed: {path.name}")


def _source_set(root: Path, base: Path) -> str:
    """Bind every local Python module, including lazy owner and reader imports."""
    digest = hashlib.sha256()
    if not base.is_dir() or base.resolve() != base:
        raise ValueError("migration code root must be a local directory")

    def fail(error: OSError) -> None:
        raise error

    for directory, subdirs, files in os.walk(base, onerror=fail):
        subdirs[:] = sorted(name for name in subdirs if name != "__pycache__")
        if any((Path(directory) / name).is_symlink() for name in subdirs):
            raise ValueError("migration code root cannot include a linked package")
        for name in sorted(files):
            if name.endswith((".py", ".so", ".pyd")):
                path = Path(directory) / name
                digest.update(
                    _json(
                        {
                            "path": path.relative_to(root).as_posix(),
                            "sha256": _sha(_require_file(path)),
                        }
                    )
                )
    return "sha256:" + digest.hexdigest()


def _code(binding: HelperBinding | OwnerMigrationRoute, root: Path) -> dict[str, str]:
    from tools.ops_runners.migrations.contracts import load_contract

    # A change to a transitive validator must invalidate the plan even for an
    # example which happens to produce the same output under the new rule.
    code = {}
    for package in ("polisyos", "tools"):
        spec = find_spec(package)
        if spec is None or not spec.origin:
            raise ValueError(f"unavailable migration package: {package}")
        base = Path(spec.origin).parent
        if not base.is_relative_to(root):
            raise ValueError("migration package outside the selected workspace")
        code[package] = _source_set(root, base)
    if binding.route_kind == "database_copy":
        if binding.implementation != "tools.ops_runners.migrations.migrate_duckdb_to_pg":
            raise ValueError("unrecognized database copy owner")
        contract = load_contract(root)["migration_contracts"]
        for name in contract["forward_sequence"]:
            path = root / contract["sequence_root"] / name
            if not path.resolve().is_relative_to(root):
                raise ValueError("database sequence escapes the workspace")
            code[path.relative_to(root).as_posix()] = _sha(_require_file(path))
    return code


@dataclass(frozen=True)
class _Context:
    environment: MigrationEnvironment
    tenant_id: str
    actor: str
    origin: str
    event_time: datetime
    record_time: datetime

    def metadata(self) -> _Object:
        return {
            "environment": self.environment,
            "tenant_id": self.tenant_id,
            "actor": self.actor,
            "origin": self.origin,
            "event_time": self.event_time,
            "record_time": self.record_time,
        }

    def wire(self) -> _Object:
        return {
            **self.metadata(),
            "environment": self.environment.model_dump(mode="json"),
            "event_time": self.event_time.isoformat(),
            "record_time": self.record_time.isoformat(),
        }


def _at(raw: str | None) -> datetime:
    value = datetime.fromisoformat(raw or "")
    if value.utcoffset() is None:
        raise ValueError("migration time requires a UTC offset")
    return value


@dataclass(frozen=True)
class _Document:
    source: _Object
    target: _Object
    rule: MigrationRule
    evidence: _Object

    def reconcile(self, generation: Path, scope: _Context, previous: _Object | None) -> _Object:
        from polisyos.runtime.persistence.migration import (
            persist_document_migration,
            verify_document_migration,
        )

        target_path = generation / "target.json"
        raw = _json(self.target)
        if previous is None:
            _put_once(target_path, raw)
        elif _require_file(target_path) != raw:
            raise ValueError("retained migration target changed")
        ref = ArtifactRef.model_validate(previous["receipt_ref"]) if previous is not None else None
        store = FileSystemCAS(generation / "cas").for_tenant(scope.tenant_id)
        if self.rule.family == "record_session":
            from tools.ops_runners.migrations.session import migrate_session

            source_ref = None
            selected = self.evidence.get("source_selection")
            if selected is not None:
                from tools.ops_runners.migrations.selected_session import read_selected_session

                source_ref = ArtifactRef.model_validate(selected["material"]["ref"])
                root = Path(selected["root"])
                if ref is None:
                    view = read_selected_session(root, source_ref, tenant_id=scope.tenant_id)
                    if view.evidence(root) != selected or _json(view.value) != _json(self.source):
                        raise ValueError("selected session changed before import")
                    store.import_exact_view(
                        view.raw,
                        view.manifest,
                        artifact_id=source_ref,
                        signature_bytes=view.signature,
                    )
                copied = read_selected_session(
                    generation / "cas", source_ref, tenant_id=scope.tenant_id
                )
                if copied.evidence(root) != selected:
                    raise ValueError("generation lost selected session bytes")

            ref, receipt = migrate_session(
                store,
                source=self.source,
                target=self.target,
                receipt_ref=ref,
                source_ref=source_ref,
                **scope.metadata(),
            )
        else:
            if ref is None:
                ref = persist_document_migration(
                    store,
                    source=self.source,
                    target=self.target,
                    rule=self.rule,
                    **scope.metadata(),
                )
            metadata = scope.metadata()
            metadata["expected_environment"] = metadata.pop("environment")
            receipt = verify_document_migration(
                store,
                ref,
                expected_source=self.source,
                expected_target=self.target,
                current_rule=self.rule,
                **metadata,
            )
        selected = self.evidence.get("source_selection")
        if selected is not None and receipt.source.model_dump(mode="json") != selected["material"]:
            raise ValueError("source profile changed during offline copy")
        if receipt.result.outcome != "converted" or receipt.rule != self.rule:
            raise ValueError("selected receipt did not reconcile to the planned rule")
        return {
            "receipt_ref": ref.model_dump(mode="json"),
            "source": receipt.source.model_dump(mode="json"),
            "target": receipt.result.target.model_dump(mode="json"),
            "path": target_path.name,
        }


def read_reconciled_document(
    generation: Path,
    *,
    tenant_id: str,
    expected_reconciliation_sha256: str,
    selected_target: ArtifactRef,
) -> MigrationReceipt:
    """Open one pinned migration audit through its retained views, without the old source.

    The caller supplies the independently retained reconciliation digest and the
    target selected by the reader. An internally consistent neighbouring copy
    cannot replace either of them. This reads historical evidence only. It
    neither admits new uses nor asserts that the original rules still apply.
    """
    from polisyos.core.canon import CanonSpec, to_canonical_bytes
    from polisyos.runtime.persistence.migration import read_migration_history

    if generation.resolve(strict=True) != generation or not generation.is_dir():
        raise ValueError("expected a canonical generation directory")
    seal = _require_file(generation / "reconciled.json")
    if _sha(seal) != expected_reconciliation_sha256:
        raise ValueError("reconciliation differs from selected digest")
    result = json.loads(seal)
    raw_plan = _require_file(generation / "plan.json")
    if (
        result.get("state") != "reconciled_inactive"
        or result.get("schema_version") != "1.0"
        or _sha(raw_plan) != result.get("plan_sha256")
    ):
        raise ValueError("expected a reconciled inactive migration plan")
    plan = json.loads(raw_plan)
    scope = plan["scope"]
    if (
        plan.get("generation") != str(generation)
        or plan.get("schema_version") != "1.0"
        or plan.get("activation") != "not_requested"
        or plan.get("purpose") != "migration_verification"
        or scope["tenant_id"] != tenant_id
        or "database" in plan
    ):
        raise ValueError("migration plan scope mismatch")
    reconciliation = result["reconciliation"]
    selector = ArtifactRef.model_validate(selected_target.model_dump(mode="json"))
    if (
        not selector.manifest_profile_sha256
        or selector.model_dump(mode="json") != reconciliation["target"]["ref"]
    ):
        raise ValueError("selected target differs from reconciled generation")
    receipt_ref = ArtifactRef.model_validate(reconciliation["receipt_ref"])
    if _require_file(generation / "selected-receipt.json") != _json(
        {"receipt_ref": reconciliation["receipt_ref"]}
    ):
        raise ValueError("retained receipt selection changed")
    store = FileSystemCAS.open_existing_read_only_for_tenant(
        generation / "cas", tenant_id=tenant_id
    )
    event = read_migration_history(store, receipt_ref, tenant_id=tenant_id)
    if (
        event.result.outcome != "converted"
        or event.source.model_dump(mode="json") != reconciliation["source"]
        or event.result.target.model_dump(mode="json") != reconciliation["target"]
        or event.rule.model_dump(mode="json") != plan["rule"]
        or event.rule.family != plan["artifact"]
        or event.environment.model_dump(mode="json") != scope["environment"]
        or event.actor != scope["actor"]
        or event.origin != scope["origin"]
        or event.event_time != _at(scope["event_time"])
        or event.record_time != _at(scope["record_time"])
    ):
        raise ValueError("observed receipt differs from reconciled generation")
    payload = _require_file(generation / "target.json")
    if (
        reconciliation["path"] != "target.json"
        or _sha(payload) != plan["target_sha256"]
        or to_canonical_bytes(json.loads(payload), spec=CanonSpec(forbid_floats=False))
        != store.get_bytes(selector)
    ):
        raise ValueError("retained target differs from selected view")
    return event


def _document(
    args: argparse.Namespace,
    binding: HelperBinding | OwnerMigrationRoute,
    source: Path,
    decode: Callable[[Path, bytes], tuple[_Object, str]],
    convert: Callable[
        [_Object], tuple[HelperBinding | OwnerMigrationRoute, _Object, tuple[str, ...]]
    ],
) -> _Document:
    from tools.ops_runners.migrations.references import document_references

    raw = _require_file(source)
    data, fmt = decode(source, raw)
    selection: _Object | None = None
    if args.source_cas is not None:
        from tools.ops_runners.migrations.selected_session import read_selected_session

        ref = ArtifactRef.model_validate(data)
        cas = args.source_cas.resolve(strict=True)
        candidate = read_selected_session(cas, ref, tenant_id=args.tenant_id)
        data = candidate.value
        selection = candidate.evidence(cas)
        fmt = "selected_record_session"
    initial = _json(data)
    actual, target, steps = convert(data)
    if actual != binding or _json(data) != initial or not isinstance(target, dict):
        raise ValueError("owner changed the input, route or output shape")
    references = document_references(binding.artifact, data, target, source_path=source)
    if binding.artifact == "record_session":
        from polisyos.runtime.persistence.migration import RECORD_SESSION_RULE

        rule = RECORD_SESSION_RULE
        if binding.implementation != rule.converter:
            raise ValueError("record_session receipt owner mismatch")
    else:
        field = (
            binding.source_version_field if isinstance(binding, HelperBinding) else None
        ) or "schema_version"
        start = data.get(field)
        end = target.get(field)
        if not isinstance(start, str) or not isinstance(end, str):
            raise ValueError("source and target must declare their schema versions")
        rule = MigrationRule(
            family=binding.artifact,
            owner=binding.owner,
            converter=binding.implementation,
            source_version=start,
            target_version=end,
            version="1.0",
        )
    evidence = {
        "source_sha256": _sha(raw),
        "source_size_bytes": len(raw),
        "format": fmt,
        "references": references,
        "rule": rule.model_dump(mode="json"),
        "steps": list(steps) or [binding.implementation],
        "target_sha256": _sha(_json(target)),
        "target_format": "json",
    }
    if binding.artifact == "record_session":
        # Raw import retains only the wire evidence. The conversion proves request
        # identities, never the existence or scope of a historical CAS profile.
        evidence["version_basis"] = (
            "strict_v1_wire_import"
            if selection is None
            else "selected_manifest.artifact_schema.version"
        )
        evidence["source_selection"] = selection
    return _Document(data, target, rule, evidence)


def _destination(path: Path, source: Path) -> Path:
    parent = path.parent.resolve(strict=True)
    if path.name in {"", ".", ".."} or not parent.is_dir() or path.is_symlink():
        raise ValueError("generation requires a dedicated directory")
    dest = parent / path.name
    if source.is_relative_to(dest) or (dest.exists() and not dest.is_dir()):
        raise ValueError("migration input and generation must be separate")
    if dest.exists():
        for entry in dest.rglob("*"):
            if entry.is_symlink() or (
                not entry.is_dir() and (not entry.is_file() or entry.stat().st_nlink != 1)
            ):
                raise ValueError("generation contains an unsafe file")
        if not (dest / "plan.json").is_file():
            raise ValueError("generation directory has no original plan")
    return dest


def _check_document(document: _Document, source: Path, scope: _Context) -> None:
    from tools.ops_runners.migrations.references import document_references

    if _sha(_require_file(source)) != document.evidence["source_sha256"]:
        raise ValueError("migration source bytes changed")
    selected = document.evidence.get("source_selection")
    if selected is not None:
        from tools.ops_runners.migrations.selected_session import read_selected_session

        ref = ArtifactRef.model_validate(selected["material"]["ref"])
        root = Path(selected["root"])
        view = read_selected_session(root, ref, tenant_id=scope.tenant_id)
        if view.evidence(root) != selected or _json(view.value) != _json(document.source):
            raise ValueError("selected source changed")
    current = document_references(
        document.rule.family, document.source, document.target, source_path=source
    )
    if current != document.evidence["references"]:
        raise ValueError("migration payload reference changed")


def _database(
    args: argparse.Namespace, source: Path, prior: _Object | None, completed: _Object | None
) -> tuple[DatabaseCopyPlan, str]:
    from tools.ops_runners.migrations.migrate_duckdb_to_pg import (
        DatabaseCopyPlan,
        DatabaseCopyResult,
        prepare_database_copy,
        validate_database_replay,
    )

    if (
        args.target_version is not None
        or not args.expected_database
        or not args.pg_dsn_env
        or not os.environ.get(args.pg_dsn_env)
    ):
        raise ValueError(
            "database copy requires --expected-database and --pg-dsn-env, without --to"
        )
    dsn = os.environ[args.pg_dsn_env]
    observed = prepare_database_copy(
        duckdb_path=source,
        pg_dsn=dsn,
        tenant_id=args.tenant_id,
        batch_size=1000 if args.batch_size is None else args.batch_size,
        expected_database=args.expected_database,
    )
    if prior is None:
        return observed, dsn
    original = DatabaseCopyPlan.model_validate_json(_json(prior["database"]))
    if completed is not None or original != observed:
        result = (
            DatabaseCopyResult.model_validate_json(_json(completed["reconciliation"]))
            if completed is not None
            else None
        )
        validate_database_replay(original, observed, result)
    return original, dsn


def _apply_database(
    args: argparse.Namespace, source: Path, plan: DatabaseCopyPlan, dsn: str
) -> _Object:
    from tools.ops_runners.migrations.migrate_duckdb_to_pg import (
        execute_database_copy,
        prepare_database_copy,
        validate_database_replay,
    )

    settings = {"duckdb_path": source, "pg_dsn": dsn, "batch_size": plan.batch_size}
    before = prepare_database_copy(
        **settings, tenant_id=args.tenant_id, expected_database=args.expected_database
    )
    if before != plan:
        validate_database_replay(plan, before, None)
    result = execute_database_copy(plan, **settings)
    after = prepare_database_copy(
        **settings, tenant_id=args.tenant_id, expected_database=args.expected_database
    )
    validate_database_replay(plan, after, result)
    return result.model_dump(mode="json")


def run_generation(
    args: argparse.Namespace,
    *,
    root: Path,
    decode: Callable[[Path, bytes], tuple[_Object, str]],
    convert: Callable[
        [_Object], tuple[HelperBinding | OwnerMigrationRoute, _Object, tuple[str, ...]]
    ],
) -> _Object:
    """Execute the dry-run plan, sealing only a fully reconciled inactive generation.

    The original plan remains the replay anchor across interrupts and repeats.
    A completed generation is verified from the source, current owners, selected
    artifacts and destination. No success marker, current pointer or target is
    synthesized by a dry run.
    """
    if not (args.actor or "").strip() or not (args.tenant_id or "").strip():
        raise ValueError("migration requires --actor and --tenant-id")
    event, record = _at(args.event_time), _at(args.record_time)
    if record < event:
        raise ValueError("migration record precedes event")
    environment = inspect_migration_environment(root)
    source = args.input.resolve(strict=True)
    if not source.is_file():
        raise ValueError("migration source must be a regular file")
    dest = _destination(args.generation, source)
    if args.source_cas is not None:
        cas = args.source_cas.resolve(strict=True)
        if dest.is_relative_to(cas) or cas.is_relative_to(dest):
            raise ValueError("generation and source CAS must not overlap")
    plan_path, seal = dest / "plan.json", dest / "reconciled.json"
    prior = json.loads(_require_file(plan_path)) if dest.exists() else None
    completed = json.loads(_require_file(seal)) if seal.exists() else None
    scope = _Context(environment, args.tenant_id, args.actor, source.as_uri(), event, record)
    contract = _sha(_require_file(root / CONTRACT_PATH))
    binding = validate_migration_binding(args.artifact, root)
    code = _code(binding, root)
    plan: _Object = {
        "schema_version": "1.0",
        "artifact": binding.artifact,
        "owner": binding.owner,
        "route": binding.route_kind,
        "implementation": binding.implementation,
        "contract_sha256": contract,
        "code": code,
        "generation": str(dest),
        "scope": scope.wire(),
        "purpose": "migration_verification",
        "activation": "not_requested",
    }
    document = None
    database = None
    if binding.route_kind == "database_copy":
        database, dsn = _database(args, source, prior, completed)
        plan["database"] = database.model_dump(mode="json")
        plan["steps"] = [
            binding.implementation + ".prepare_database_copy",
            binding.implementation + ".execute_database_copy",
        ]
    else:
        document = _document(args, binding, source, decode, convert)
        plan.update(document.evidence)
        _check_document(document, source, scope)

    def check_inputs() -> None:
        if (
            _sha(_require_file(root / CONTRACT_PATH)) != contract
            or _code(binding, root) != code
            or args.input.resolve(strict=True) != source
            or _sha(_require_file(root / "uv.lock")) != environment.deps_lock_hash
            or _sha(_require_file(root / "pyproject.toml")) != environment.project_sha256
        ):
            raise ValueError("migration inputs changed during execution")

    check_inputs()
    raw_plan = _json(plan)
    digest = _sha(raw_plan)
    if args.expected_plan is not None and digest != args.expected_plan:
        raise ValueError("migration plan differs from expected dry run")
    if prior is not None and _require_file(plan_path) != raw_plan:
        raise ValueError("generation was prepared under another plan")
    if args.dry_run:
        return {"plan_sha256": digest, "dry_run": True, "plan": plan}
    if args.expected_plan != digest:
        raise ValueError("applying a generation requires the exact dry-run plan")
    if prior is None:
        dest.mkdir(mode=0o700)
        _put_once(plan_path, raw_plan)
    if document is not None:
        selected = dest / "selected-receipt.json"
        # Preserve the selected profile across an interruption before final reconciliation.
        # Replaying put_json would issue additional ownership generations.
        previous = (
            json.loads(_require_file(selected))
            if completed is not None or selected.exists()
            else None
        )
        if previous is not None and (
            not isinstance(previous, dict) or set(previous) != {"receipt_ref"}
        ):
            raise ValueError("invalid selected receipt checkpoint")
        reconciliation = document.reconcile(dest, scope, previous)
        _put_once(selected, _json({"receipt_ref": reconciliation["receipt_ref"]}))
        _check_document(document, source, scope)
    elif database is not None:
        reconciliation = (
            completed["reconciliation"]
            if completed is not None
            else _apply_database(args, source, database, dsn)
        )
    else:
        raise ValueError("no migration prepared")
    check_inputs()
    if _require_file(plan_path) != raw_plan:
        raise ValueError("generation plan changed during migration")
    summary = {
        "schema_version": "1.0",
        "plan_sha256": digest,
        "state": "reconciled_inactive",
        "reconciliation": reconciliation,
    }
    raw_summary = _json(summary)
    _put_once(seal, raw_summary)
    if document is not None:
        read_reconciled_document(
            dest,
            tenant_id=scope.tenant_id,
            expected_reconciliation_sha256=_sha(raw_summary),
            selected_target=ArtifactRef.model_validate(reconciliation["target"]["ref"]),
        )
    return summary
