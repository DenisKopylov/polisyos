"""Exercise the real migration owners, isolated generation and selected CAS readback."""

from __future__ import annotations

import hashlib
import json
import platform
from importlib import metadata
from pathlib import Path

import pytest

from polisyos.core.artifacts import ArtifactRef
from polisyos.core.contracts.migration import MigrationEnvironment
from tools.ops_runners.migrations import generation, migrate

pytestmark = pytest.mark.unit
_DATA = Path("tests/_data/migrations")
_GOLD = Path("tests/_golden/contract/migrations")
_SCOPE = [
    "--actor",
    "offline-operator",
    "--tenant-id",
    "synthetic-only",
    "--event-time",
    "2026-10-16T09:00:01Z",
    "--record-time",
    "2026-10-17T09:00:00Z",
]


def _hash(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(autouse=True)
def _local_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    def inspect(root: Path) -> MigrationEnvironment:
        return MigrationEnvironment(
            profile="local_rehearsal",
            project_sha256=_hash(root / "pyproject.toml"),
            deps_lock_hash=_hash(root / "uv.lock"),
            python=platform.python_version(),
            platform=platform.platform(),
            components=tuple(
                f"{package}=={metadata.version(package)}"
                for package in ("pydantic-core", "pydantic")
            ),
        )

    monkeypatch.setattr(generation, "inspect_migration_environment", inspect)


def _tree(root: Path) -> dict[str, tuple[str, int]]:
    return {
        str(p.relative_to(root)): (_hash(p), p.stat().st_mtime_ns)
        for p in root.rglob("*")
        if p.is_file()
    }


@pytest.mark.parametrize(
    ("family", "sample", "gold"),
    [
        ("policy_ir", "policy_ir_current_1_0", "policy_ir_current_1_0"),
        ("dataset_manifest", "dataset_manifest_0_9", "dataset_manifest_1_0"),
        ("run_manifest", "run_manifest_v1", "run_manifest_path_only"),
        ("record_session", "blind_session_v1", "blind_session_v2"),
        ("record_session", "../fabric/migrations/record_session_v1", "record_session_v2"),
    ],
)
def test_rehearse_apply_and_reopen_same_selected_generation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], family: str, sample: str, gold: str
) -> None:
    source = _DATA / (sample + ".json")
    original = source.read_bytes()
    dest = tmp_path / "next"
    args = [family, str(source), "--generation", str(dest), *_SCOPE]
    assert migrate.main([*args, "--dry-run"]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["plan"]["source_sha256"] == _hash(source)
    assert not dest.exists()
    apply = [*args, "--expected-plan", dry["plan_sha256"]]
    assert migrate.main(apply) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "reconciled_inactive"
    assert result["plan_sha256"] == dry["plan_sha256"] == _hash(dest / "plan.json")
    assert json.loads((dest / "target.json").read_bytes()) == json.loads(
        (_GOLD / (gold + ".json")).read_bytes()
    )
    selected = result["reconciliation"]
    assert selected["source"]["ref"]["manifest_profile_sha256"]
    assert selected["target"]["ref"]["manifest_profile_sha256"]
    assert selected["receipt_ref"]["manifest_profile_sha256"]
    assert result == json.loads((dest / "reconciled.json").read_bytes())
    snapshot = _tree(dest)
    reopened = generation.read_reconciled_document(
        dest,
        tenant_id="synthetic-only",
        expected_reconciliation_sha256=_hash(dest / "reconciled.json"),
        selected_target=ArtifactRef.model_validate(selected["target"]["ref"]),
    )
    assert reopened.result.outcome == "converted" and reopened.rule.family == family
    assert reopened.result.target.model_dump(mode="json") == selected["target"]
    assert _tree(dest) == snapshot
    assert migrate.main(apply) == 0
    assert json.loads(capsys.readouterr().out) == result
    assert _tree(dest) == snapshot
    assert source.read_bytes() == original and not (tmp_path / "current").exists()


def test_reopen_without_original_input_rejects_a_valid_sibling_session(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    selector = []
    for i, name in enumerate(("blind_session_v1", "../fabric/migrations/record_session_v1")):
        path = tmp_path / f"fixture-{i}.json"
        path.write_bytes((_DATA / f"{name}.json").read_bytes())
        dest = tmp_path / f"generation-{i}"
        args = ["record_session", str(path), "--generation", str(dest), *_SCOPE]
        assert migrate.main([*args, "--dry-run"]) == 0
        digest = json.loads(capsys.readouterr().out)["plan_sha256"]
        assert migrate.main([*args, "--expected-plan", digest]) == 0
        result = json.loads(capsys.readouterr().out)
        path.rename(tmp_path / f"unavailable-{i}.json")
        ref = ArtifactRef.model_validate(result["reconciliation"]["target"]["ref"])
        event = generation.read_reconciled_document(
            dest,
            tenant_id="synthetic-only",
            expected_reconciliation_sha256=_hash(dest / "reconciled.json"),
            selected_target=ref,
        )
        assert event.result.outcome == "converted"
        selector.append((dest, ref, event.result.target.schema_version))
    left, right = selector
    assert left[2] == right[2] and left[1] != right[1]
    before = _tree(tmp_path)
    with pytest.raises(ValueError, match="selected target differs from reconciled generation"):
        generation.read_reconciled_document(
            left[0],
            tenant_id="synthetic-only",
            expected_reconciliation_sha256=_hash(left[0] / "reconciled.json"),
            selected_target=right[1],
        )
    assert _tree(tmp_path) == before


def test_refuse_changed_source_or_scope_before_first_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "source.json"
    source.write_bytes((_DATA / "dataset_manifest_0_9.json").read_bytes())
    dest = tmp_path / "retained"
    args = ["dataset_manifest", str(source), "--generation", str(dest), *_SCOPE]
    assert migrate.main([*args, "--dry-run"]) == 0
    digest = json.loads(capsys.readouterr().out)["plan_sha256"]
    apply = [*args, "--expected-plan", digest]
    with pytest.raises(ValueError, match="differs"):
        migrate.main([*apply, "--tenant-id", "elsewhere"])
    source.write_bytes(source.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="differs"):
        migrate.main(apply)
    assert not dest.exists()


def test_interrupted_generation_resumes_without_activation_or_duplicate_artifacts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _DATA / "dataset_manifest_0_9.json"
    dest = tmp_path / "retained"
    args = ["dataset_manifest", str(source), "--generation", str(dest), *_SCOPE]
    assert migrate.main([*args, "--dry-run"]) == 0
    apply = [*args, "--expected-plan", json.loads(capsys.readouterr().out)["plan_sha256"]]
    write = generation._put_once

    def interrupt(path: Path, raw: bytes) -> None:
        if path.name == "reconciled.json":
            raise InterruptedError("interrupted after selected CAS verification")
        write(path, raw)

    with monkeypatch.context() as patch:
        patch.setattr(generation, "_put_once", interrupt)
        with pytest.raises(InterruptedError):
            migrate.main(apply)
    snapshot = _tree(dest)
    assert (dest / "target.json").is_file() and "reconciled.json" not in snapshot
    assert not (tmp_path / "current").exists()
    assert migrate.main(apply) == 0
    sealed = _tree(dest)
    assert set(sealed) - set(snapshot) == {"reconciled.json"}
    assert all(sealed[name][0] == value[0] for name, value in snapshot.items())
    assert not (tmp_path / "current").exists()


@pytest.mark.parametrize("file", ["plan.json", "reconciled.json", "target.json"])
def test_replay_refuses_retained_byte_drift_without_repair(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], file: str
) -> None:
    source = _DATA / "policy_ir_current_1_0.json"
    dest = tmp_path / "retained"
    args = ["policy_ir", str(source), "--generation", str(dest), *_SCOPE]
    assert migrate.main([*args, "--dry-run"]) == 0
    apply = [*args, "--expected-plan", json.loads(capsys.readouterr().out)["plan_sha256"]]
    assert migrate.main(apply) == 0
    path = dest / file
    path.write_bytes(path.read_bytes() + b" ")
    snapshot = _tree(dest)
    with pytest.raises(ValueError):
        migrate.main(apply)
    assert _tree(dest) == snapshot


@pytest.mark.parametrize(
    "bad", [b'{"schema_version":"0.9","schema_version":"0.9"}', b'{"a":NaN}', b'["not an object"]']
)
def test_bad_document_cannot_create_a_generation(tmp_path: Path, bad: bytes) -> None:
    source = tmp_path / "draft.json"
    source.write_bytes(bad)
    with pytest.raises(ValueError):
        migrate.main(
            [
                "dataset_manifest",
                str(source),
                "--generation",
                str(tmp_path / "next"),
                *_SCOPE,
                "--dry-run",
            ]
        )
    assert not (tmp_path / "next").exists()


def _up(document: dict[str, object]) -> dict[str, object]:
    return {**document, "schema_version": "1.1.0", "unit": "count"}


def _finish(document: dict[str, object]) -> dict[str, object]:
    return {**document, "schema_version": "1.2.0", "meaning": "events"}


def _different_finish(document: dict[str, object]) -> dict[str, object]:
    return {**document, "schema_version": "1.2.0", "meaning": "persons"}


def test_apply_trusted_graph_without_installing_edges(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from polisyos.data_forge.kernel import DataForgeValidationError
    from polisyos.data_forge.kernel.schemas.migrations import (
        SchemaMigrationPlan,
        SchemaMigrationRegistry,
    )

    source = tmp_path / "source.json"
    dest = tmp_path / "graph"
    document = {"schema_id": "example.events", "schema_version": "1.0.0", "value": 30}
    source.write_text(json.dumps(document))
    args = [
        "data_forge_schema_graph",
        str(source),
        "--to",
        "1.2.0",
        "--generation",
        str(dest),
        *_SCOPE,
    ]
    missing = SchemaMigrationRegistry()
    current = SchemaMigrationRegistry()
    changed = SchemaMigrationRegistry()
    for instance in (current, missing, changed):
        instance.register(
            SchemaMigrationPlan(
                schema_id="example.events",
                from_version="1.0.0",
                to_version="1.1.0",
                migration_id="fixture.unit",
            ),
            _up,
        )
    for instance, callback in ((current, _finish), (changed, _different_finish)):
        instance.register(
            SchemaMigrationPlan(
                schema_id="example.events",
                from_version="1.1.0",
                to_version="1.2.0",
                migration_id="fixture.meaning",
            ),
            callback,
        )
    before = _hash(source)
    assert migrate.main([*args, "--dry-run"], graph_registry=current) == 0
    plan = json.loads(capsys.readouterr().out)
    assert len(plan["plan"]["steps"]) == 2
    apply = [*args, "--expected-plan", plan["plan_sha256"]]
    with pytest.raises(DataForgeValidationError):
        migrate.main(apply, graph_registry=missing)
    with pytest.raises(ValueError, match="differs"):
        migrate.main(apply, graph_registry=changed)
    assert not dest.exists() and _hash(source) == before
    assert migrate.main(apply, graph_registry=current) == 0
    result = json.loads(capsys.readouterr().out)
    assert json.loads((dest / "target.json").read_bytes()) == {
        **document,
        "schema_version": "1.2.0",
        "unit": "count",
        "meaning": "events",
    }
    snapshot = _tree(dest)
    assert migrate.main(apply, graph_registry=current) == 0
    assert result == json.loads(capsys.readouterr().out)
    with pytest.raises(DataForgeValidationError):
        migrate.main(apply)
    assert _tree(dest) == snapshot and _hash(source) == before


def test_selected_recording_cannot_be_relabelled_as_a_raw_wire_import(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from polisyos.core.artifacts import (
        ArtifactRef,
        ArtifactWriteOptions,
        FileSystemCAS,
        ProducerInfo,
        SchemaInfo,
    )
    from polisyos.core.canon import CanonSpec

    cas = tmp_path / "archive"
    writer = FileSystemCAS(cas).for_tenant("synthetic-only")
    fixture = json.loads((_DATA / "blind_session_v1.json").read_bytes())

    def put(version: str) -> Path:
        ref = writer.put_json(
            fixture,
            ArtifactWriteOptions(
                kind="fabric.record_session",
                media_type="application/json",
                producer=ProducerInfo(component="archive.fixture", version="3.2"),
                schema=SchemaInfo(name="polisyos.fabric.RecordSession", version=version),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        path = tmp_path / ("ref-" + version + ".json")
        path.write_text(ref.model_dump_json())
        return path

    selector = put("1.0")
    wrong = put("2.0")
    assert (
        json.loads(wrong.read_bytes())["artifact_id"]
        == json.loads(selector.read_bytes())["artifact_id"]
    )
    before = _tree(cas)
    dest = tmp_path / "generation"
    args = [
        "record_session",
        str(selector),
        "--source-cas",
        str(cas),
        "--generation",
        str(dest),
        *_SCOPE,
    ]
    with pytest.raises(ValueError):
        migrate.main([args[0], str(wrong), *args[2:], "--dry-run"])
    assert not dest.exists() and _tree(cas) == before
    assert migrate.main([*args, "--dry-run"]) == 0
    proposal = json.loads(capsys.readouterr().out)
    plan = proposal["plan"]
    material = plan["source_selection"]["material"]
    assert material["ref"] == json.loads(selector.read_bytes())
    assert material["schema_version"] == "1.0"
    assert plan["version_basis"] == "selected_manifest.artifact_schema.version"
    apply = [*args, "--expected-plan", proposal["plan_sha256"]]
    assert migrate.main(apply) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["reconciliation"]["source"] == material
    original_ref = ArtifactRef.model_validate(material["ref"])
    original_manifest = writer.get_raw_manifest_bytes(original_ref)
    assert (
        plan["source_selection"]["manifest_sha256"]
        == "sha256:" + hashlib.sha256(original_manifest).hexdigest()
    )
    reopened = FileSystemCAS.open_existing_read_only_for_tenant(
        dest / "cas", tenant_id="synthetic-only"
    )
    assert reopened.get_raw_manifest_bytes(original_ref) == original_manifest
    assert migrate.main(apply) == 0
    assert _tree(cas) == before
    assert json.loads((dest / "target.json").read_bytes()) == json.loads(
        (_GOLD / "blind_session_v2.json").read_bytes()
    )
