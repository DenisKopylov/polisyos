"""Independent, hash-bound fixture manifest and migration consumer controls for 08.13."""

from __future__ import annotations

import base64
import copy
import hashlib
import importlib.util
import inspect
import json
import tomllib
from pathlib import Path
from typing import Literal

import aiohttp
import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

pytestmark = pytest.mark.unit

PRODUCT_ROOT = Path(__file__).resolve().parents[3]
MANIFEST_PATH = PRODUCT_ROOT / "tests/_data/migrations/manifest.json"
EXPECTED_MANIFEST_SHA256 = "3ed1b9220fd45855fcf4d95c9cba94e69522ab1db6bcbc3019808cb5d05f6a8f"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json_sha256(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return _sha256(encoded)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _BoundFile(_StrictModel):
    path: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    schema_version: str | None


class _SourceFile(_BoundFile):
    source_kind: str = Field(min_length=1)
    seed: str = Field(min_length=1)
    rights_basis: str = Field(min_length=1)
    provenance_path: str | None
    provenance_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class _FixtureEntry(_StrictModel):
    fixture_id: str = Field(min_length=1)
    control_set: Literal["working", "held_out"]
    family: Literal[
        "dataset_manifest", "run_manifest", "policy_ir", "record_session", "duckdb_to_postgresql"
    ]
    route: str = Field(min_length=1)
    owner: str = Field(min_length=1)
    schema_from: str = Field(min_length=1)
    schema_to: str = Field(min_length=1)
    rule_version: str | None
    source: _SourceFile
    expected: _BoundFile
    supporting_sources: list[_BoundFile]
    license_id: str = Field(min_length=1)
    license_notice_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    purpose: str = Field(min_length=1)
    allowed_use: list[str]
    prohibited_use: list[str]
    population: str | None
    estimand: str | None
    identity_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _bind_identity(self) -> _FixtureEntry:
        body = self.model_dump(mode="json", exclude={"identity_sha256"})
        if self.identity_sha256 != _canonical_json_sha256(body):
            raise ValueError("migration_fixture_identity_mismatch")
        return self


class _Route(_StrictModel):
    artifact: str = Field(min_length=1)
    owner: str = Field(min_length=1)
    route_kind: str = Field(min_length=1)
    implementation: str = Field(min_length=1)
    source_version_field: str | None
    version_pairs: list[list[str]]
    coverage_status: Literal["fixture_ready"]
    fixture_id: str


class _DataForgeAbsence(_StrictModel):
    owner: str
    registry_class: str
    status: Literal["no_default_registered_edges"]
    registered_edges: list[str]
    source: _BoundFile
    purpose: str


class _MigrationFixtureManifest(_StrictModel):
    schema_version: Literal["1.0"]
    manifest_id: str
    owner: str
    purpose: str
    license_notice: _BoundFile
    fixtures: list[_FixtureEntry]
    routes: list[_Route]
    data_forge_absence: _DataForgeAbsence


def _load_manifest() -> tuple[bytes, _MigrationFixtureManifest]:
    raw = MANIFEST_PATH.read_bytes()
    assert _sha256(raw) == EXPECTED_MANIFEST_SHA256
    return raw, _MigrationFixtureManifest.model_validate_json(raw)


def _assert_bound_file(binding: _BoundFile) -> bytes:
    path = PRODUCT_ROOT / binding.path
    assert not path.is_symlink()
    assert path.resolve() == path.absolute()
    data = path.read_bytes()
    assert _sha256(data) == binding.sha256
    return data


def _fixture_by_family(manifest: _MigrationFixtureManifest, family: str) -> _FixtureEntry:
    [entry] = [
        candidate
        for candidate in manifest.fixtures
        if candidate.family == family and candidate.control_set == "working"
    ]
    return entry


def _load_existing_trinity_corpus() -> tuple[dict[str, object], str]:
    source = PRODUCT_ROOT / "tests/unit/remediation/test_mig_05.py"
    spec = importlib.util.spec_from_file_location("_mig05_canonical_ir_corpus", source)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    function = module._canonical_trinity_payload
    function_source = inspect.getsource(function).encode("utf-8")
    return function(), _sha256(function_source)


def test_fixture_manifest_is_strict_and_binds_all_source_and_golden_bytes() -> None:
    _, manifest = _load_manifest()
    _assert_bound_file(manifest.license_notice)
    assert manifest.owner == "team-quality"
    assert len(manifest.fixtures) == len({x.fixture_id for x in manifest.fixtures}) == 6
    assert {entry.control_set for entry in manifest.fixtures} == {"working", "held_out"}
    assert sum(entry.control_set == "held_out" for entry in manifest.fixtures) == 1
    for entry in manifest.fixtures:
        assert entry.license_notice_sha256 == manifest.license_notice.sha256
        assert entry.license_id.startswith("PolicyOS proprietary")
        assert entry.allowed_use == ["repository-local migration tests"]
        assert "client data" in entry.prohibited_use
        assert entry.population is None and entry.estimand is None
        assert entry.schema_from == entry.source.schema_version
        assert entry.schema_to == entry.expected.schema_version
        _assert_bound_file(entry.source)
        _assert_bound_file(entry.expected)
        for supporting in entry.supporting_sources:
            _assert_bound_file(supporting)
    ir_entry = _fixture_by_family(manifest, "policy_ir")
    assert ir_entry.source.provenance_path == (
        "tests/unit/remediation/test_mig_05.py::_canonical_trinity_payload"
    )
    assert ir_entry.source.provenance_sha256 is not None


def test_fixture_identity_rejects_rebinding_under_an_existing_id() -> None:
    raw, _ = _load_manifest()
    original = json.loads(raw)
    mutations = (
        lambda entry: entry["source"].__setitem__("sha256", "0" * 64),
        lambda entry: entry["source"].__setitem__("seed", "changed-seed"),
        lambda entry: entry.__setitem__("license_id", "unreviewed-license"),
        lambda entry: entry["source"].__setitem__("schema_version", "9.9"),
        lambda entry: entry["source"].__setitem__("source_kind", "client"),
        lambda entry: entry.__setitem__("schema_to", "9.9"),
        lambda entry: entry.__setitem__("purpose", "public benchmark input"),
        lambda entry: entry["expected"].__setitem__("sha256", "1" * 64),
    )
    for mutate in mutations:
        changed = copy.deepcopy(original)
        mutate(changed["fixtures"][0])
        with pytest.raises(ValidationError, match="migration_fixture_identity_mismatch"):
            _MigrationFixtureManifest.model_validate(changed)

    changed = copy.deepcopy(original)
    changed["fixtures"][0]["unreviewed"] = True
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        _MigrationFixtureManifest.model_validate(changed)


def test_registered_routes_match_fixture_owners_and_data_forge_refuses_absent_edges() -> None:
    _, manifest = _load_manifest()
    contract = tomllib.loads((PRODUCT_ROOT / "ops/migrations/migration-contracts.toml").read_text())
    bindings = {item["artifact"]: item for item in contract["helper_binding"]}
    routes = {item.artifact: item for item in manifest.routes}
    assert set(routes) == set(bindings) | {"record_session"}
    for artifact, binding in bindings.items():
        route = routes[artifact]
        assert route.owner == binding["owner"]
        assert route.route_kind == binding["route_kind"]
        assert route.implementation == binding["implementation"]
        assert route.source_version_field == binding.get("source_version_field")
        assert route.version_pairs == binding.get("version_pairs", [])
    assert len(routes) == len(manifest.routes)
    assert len(bindings) == len(contract["helper_binding"])
    for family, route in routes.items():
        entry = _fixture_by_family(manifest, family)
        assert route.fixture_id == entry.fixture_id
        assert entry.owner == route.owner
        assert entry.route == route.implementation
        if route.version_pairs:
            assert [entry.schema_from, entry.schema_to] in route.version_pairs

    assert manifest.data_forge_absence.registered_edges == []
    _assert_bound_file(manifest.data_forge_absence.source)
    from polisyos.data_forge.kernel import DataForgeValidationError
    from polisyos.data_forge.kernel.schemas.migrations import SchemaMigrationRegistry

    with pytest.raises(DataForgeValidationError, match="no schema migration path registered"):
        SchemaMigrationRegistry().plan_path(
            schema_id="08.13.no-default-route",
            from_version="0.1.0",
            to_version="1.0.0",
        )


def test_dataset_manifest_migrates_to_independent_dto_golden(tmp_path: Path) -> None:
    from polisyos.fabric.identity.manifest import DatasetManifest
    from tools.ops_runners.migrations.migrate import main as migrate

    _, manifest = _load_manifest()
    entry = _fixture_by_family(manifest, "dataset_manifest")
    source_bytes = _assert_bound_file(entry.source)
    source = json.loads(source_bytes)
    rows_bytes = _assert_bound_file(entry.supporting_sources[0])
    assert source["rawHash"] == "sha256:" + _sha256(rows_bytes)
    assert source["row_count"] == len(json.loads(rows_bytes)["records"])
    input_path = tmp_path / "dataset_manifest_0_9.json"
    output_path = tmp_path / "dataset_manifest_1_0.json"
    input_path.write_bytes(source_bytes)
    assert migrate(["dataset_manifest", str(input_path), str(output_path)]) == 0
    converted = json.loads(output_path.read_bytes())
    expected = json.loads(_assert_bound_file(entry.expected))
    assert converted == expected
    accepted = DatasetManifest.model_validate(converted)
    assert accepted.created_at == source["created_at"]
    assert accepted.quality.coverage.time_start == source["quality"]["coverage"]["time_start"]
    assert accepted.quality.coverage.time_end == source["quality"]["coverage"]["time_end"]
    assert input_path.read_bytes() == source_bytes


def test_run_manifest_path_conversion_reopens_same_selected_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.runtime.api import resolve_artifact_path
    from polisyos.runtime.manifest import RunManifest
    from polisyos.runtime.manifest_migrations import migrate_run_manifest_paths

    _, manifest = _load_manifest()
    entry = _fixture_by_family(manifest, "run_manifest")
    monkeypatch.chdir(PRODUCT_ROOT)
    source_bytes = _assert_bound_file(entry.source)
    source = json.loads(source_bytes)
    original = copy.deepcopy(source)
    converted = migrate_run_manifest_paths(source, manifest_path=PRODUCT_ROOT / entry.source.path)
    assert converted == json.loads(_assert_bound_file(entry.expected))
    assert source == original
    accepted = RunManifest.model_validate(converted)
    selected = resolve_artifact_path(accepted.artifacts[0], run_root=Path(accepted.run_root or ""))
    expected_payload = _assert_bound_file(entry.supporting_sources[0])
    assert selected.read_bytes() == expected_payload
    assert _sha256(selected.read_bytes()) == _sha256(expected_payload)


def test_current_policy_ir_reuses_real_corpus_and_matches_hand_authored_golden() -> None:
    from polisyos.ir.migrations import IR_CURRENT_VERSION, migrate_policy_ir

    _, manifest = _load_manifest()
    entry = _fixture_by_family(manifest, "policy_ir")
    source = json.loads(_assert_bound_file(entry.source))
    corpus, provenance_sha = _load_existing_trinity_corpus()
    assert source == corpus
    assert provenance_sha == entry.source.provenance_sha256
    assert source["schema_version"] == IR_CURRENT_VERSION == "1.0"
    original = copy.deepcopy(source)
    converted = migrate_policy_ir(source)
    expected = json.loads(_assert_bound_file(entry.expected))
    assert converted == expected
    assert source == original


@pytest.mark.asyncio
async def test_record_session_working_conversion_replays_through_current_reader(
    tmp_path: Path,
) -> None:
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.fabric.connectors.testing.simulator import APISimulator, SimulatorMode
    from polisyos.fabric.data_plane.record_session_migration import migrate_record_session_1_to_2
    from polisyos.fabric.data_plane.replay_store import ReplayStore

    _, manifest = _load_manifest()
    entry = _fixture_by_family(manifest, "record_session")
    source_bytes = _assert_bound_file(entry.source)
    source = json.loads(source_bytes)
    original = copy.deepcopy(source)
    converted = migrate_record_session_1_to_2(source)
    expected = json.loads(_assert_bound_file(entry.expected))
    assert converted.to_dict() == expected
    assert converted.recorded_at == source["recorded_at"]
    assert converted.connector_datasets == source["connector_datasets"]
    assert converted.fixtures[0]["captured_at"] == source["fixtures"][0]["captured_at"]
    assert converted.fixtures[0]["request_hash"] == source["fixtures"][0]["request_hash"]
    assert source == original

    store = FileSystemCAS(tmp_path / "cas")
    replay_store = ReplayStore(store)
    selected = replay_store.save_record_session(converted)
    assert store.get_manifest(selected).artifact_schema.version == "2.0"
    loaded = replay_store.load_record_session(selected)
    assert loaded.to_dict() == expected
    replay_root = tmp_path / "replay-fixtures"
    replay_store.build_replay_fixture_dir(loaded, replay_root)

    url = "https://audit.example.invalid/records"
    simulator = APISimulator(
        mode=SimulatorMode.REPLAY,
        fixture_root=replay_root,
        connector_id="audit",
        dataset_id="policy_statuses",
    )
    async with simulator, aiohttp.ClientSession() as client, client.get(url) as response:
        assert response.status == 200
        body = await response.read()
        assert body == base64.b64decode(expected["fixtures"][0]["body"])
        records = json.loads(body)["records"]
        assert [record["status"] for record in records] == [
            "stale",
            "partial",
            "contested",
            "revoked",
            "reissued",
            "superseded",
        ]
        assert all(record["role"] == "evidence" for record in records)
        assert {record["observed_at"] for record in records} == {"2025-04-16T03:15:00+03:00"}
    simulator.assert_called_with(url)


def test_blind_session_reproduces_independent_wire_golden(tmp_path: Path) -> None:
    """Use the pre-existing request framing independently of the working capture."""
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.fabric.data_plane.record_session_migration import migrate_record_session_1_to_2
    from polisyos.fabric.data_plane.replay_store import ReplayStore
    from polisyos.runtime.persistence.migration import RECORD_SESSION_RULE

    _, manifest = _load_manifest()
    [case] = [entry for entry in manifest.fixtures if entry.control_set == "held_out"]
    working = _fixture_by_family(manifest, "record_session")
    assert case.family == working.family and case.source.sha256 != working.source.sha256
    assert case.route == RECORD_SESSION_RULE.converter == working.route
    assert case.rule_version == RECORD_SESSION_RULE.version == working.rule_version
    assert case.owner == RECORD_SESSION_RULE.owner
    source = json.loads(_assert_bound_file(case.source))
    golden = json.loads(_assert_bound_file(case.expected))
    [original] = source["fixtures"]
    [expected] = golden["fixtures"]
    assert "request_body_kind" not in original and "request_body" not in original
    assert expected == {**original, "request_body_kind": "none", "request_body": ""}
    converted = migrate_record_session_1_to_2(source)
    store = ReplayStore(FileSystemCAS(tmp_path))
    ref = store.save_record_session(converted)
    assert ReplayStore(FileSystemCAS(tmp_path)).load_record_session(ref).to_dict() == golden


def test_database_source_rebuilds_the_typed_rows_in_the_copy_oracle(tmp_path: Path) -> None:
    """Check the deterministic relation separately from the PostgreSQL rehearsal."""
    import duckdb

    _, manifest = _load_manifest()
    case = _fixture_by_family(manifest, "duckdb_to_postgresql")
    source = json.loads(_assert_bound_file(case.source))
    expected = json.loads(_assert_bound_file(case.expected))
    assert source["table"] == expected["table"] == "public.macro_history"
    assert expected["primary_key"] == ["tenant_id", "series_id", "period"]
    assert expected["columns"] == [
        "tenant_id UUID",
        "series_id TEXT",
        "period DATE",
        "value DOUBLE PRECISION",
    ]
    assert source["columns"] == [
        "tenant_id VARCHAR",
        "series_id VARCHAR",
        "period DATE",
        "value DOUBLE",
    ]
    for attempt in range(2):
        db = tmp_path / f"source-{attempt}.duckdb"
        with duckdb.connect(str(db)) as connection:
            connection.execute("CREATE SCHEMA public")
            connection.execute(
                "CREATE TABLE public.macro_history (tenant_id VARCHAR, series_id VARCHAR, period DATE, value DOUBLE)"
            )
            connection.executemany(
                "INSERT INTO public.macro_history VALUES (?,?,?,?)", source["rows"]
            )
        with duckdb.connect(str(db), read_only=True) as reader:
            rows = reader.execute(
                "SELECT tenant_id, series_id, period, value FROM public.macro_history ORDER BY tenant_id, series_id, period"
            ).fetchall()
            actual = [[a, b, c.isoformat(), d] for a, b, c, d in rows]
            assert _canonical_json_sha256(actual) == _canonical_json_sha256(expected["rows"])
