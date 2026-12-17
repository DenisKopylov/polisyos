"""Exercise exact historical and current reads through the HTTP application."""

from __future__ import annotations

import hashlib
import json
import platform
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path

import pytest
from _helpers.runtime_http import (
    _record_fixture_owner,
    _runtime_api_request,
    build_runtime_api_env_with_fixture_catalog,
    close_runtime_api_env,
)

from polisyos.core.artifacts import ArtifactRef, ArtifactWriteOptions, FileSystemCAS, SchemaInfo
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.migration import MigrationEnvironment, MigrationSuccess
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.runtime.persistence.migration import migrate_record_session, read_migration_history


def test_migration_history_and_live_replay_inspection(
    tmp_path: Path, pytestconfig: pytest.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = pytestconfig.rootpath
    env = build_runtime_api_env_with_fixture_catalog(
        tmp_path, app_kwargs={"repo_root": root}, monkeypatch=monkeypatch
    )
    try:
        tenant, cell = env["tenant_a"], env["cell_a"]
        client = env["client"]
        store = FileSystemCAS(tmp_path / ".polisyos").for_tenant(tenant, cell)
        source_payload = json.loads(
            (root / "tests/_data/fabric/migrations/record_session_v1.json").read_bytes()
        )

        def put(data: dict[str, object], version: str) -> ArtifactRef:
            return store.put_json(
                data,
                ArtifactWriteOptions(
                    kind="fabric.record_session",
                    media_type="application/json",
                    schema=SchemaInfo(name="polisyos.fabric.RecordSession", version=version),
                ),
                canon_spec=CanonSpec(forbid_floats=False),
                return_selected_profile=True,
            )

        with tenant_scope(None, tenant_id=tenant, cell_id=cell):
            source = put(source_payload, "1.0")
            receipt = migrate_record_session(
                store,
                source,
                tenant_id=tenant,
                cell_id=cell,
                environment=MigrationEnvironment(
                    profile="local_rehearsal",
                    project_sha256="sha256:"
                    + hashlib.sha256((root / "pyproject.toml").read_bytes()).hexdigest(),
                    python=platform.python_version(),
                    platform=platform.platform(),
                    deps_lock_hash="sha256:"
                    + hashlib.sha256((root / "uv.lock").read_bytes()).hexdigest(),
                    components=tuple(
                        f"{name}=={metadata.version(name)}"
                        for name in ("pydantic-core", "pydantic")
                    ),
                ),
                actor="fixture-operator",
                origin="local-rehearsal",
                event_time=datetime(2025, 4, 18, 17, tzinfo=UTC),
                record_time=datetime(2025, 4, 18, 18, 1, tzinfo=UTC),
            )
            history = read_migration_history(store, receipt, tenant_id=tenant, cell_id=cell)
            assert isinstance(history.result, MigrationSuccess)
            target = ArtifactRef.model_validate_json(history.result.target.ref.model_dump_json())
            disguised = put(source_payload, "2.0")
            future = put(source_payload, "99.0")
            assert source.artifact_id == future.artifact_id == disguised.artifact_id
        _record_fixture_owner(
            env["app"].state.runtime_api_ctx.store,
            source,
            receipt,
            target,
            disguised,
            future,
            tenant_id=tenant,
            cell_id=cell,
            runtime_api_env=env,
        )

        def get(ref: ArtifactRef, suffix: str = "", *, selected: bool = True):
            path = f"/api/v1/artifacts/{ref.artifact_id}{suffix}"
            return _runtime_api_request(
                env,
                client.get,
                path,
                params={"manifest_profile_sha256": ref.manifest_profile_sha256} if selected else {},
            )

        from polisyos.core.security.identity import PolicyOSRole
        from polisyos.runtime.http import dev_identity_middleware

        denied = get(receipt)
        assert denied.status_code == 409 and denied.json()["code"] == "migration_inspection_refused"
        claims = dev_identity_middleware.build_fixture_identity_claims().model_copy(
            update={"roles": frozenset({PolicyOSRole.ADMIN})}
        )
        monkeypatch.setattr(
            dev_identity_middleware, "build_fixture_identity_claims", lambda: claims
        )
        response = get(receipt)
        assert response.status_code == 200, response.text
        artifact = response.json()["artifact"]
        audit = artifact["migration_history"]
        assert audit["current_authority"] == "not_established"
        assert audit["source_ref"] == source.model_dump(mode="json", exclude_none=True)
        assert audit["target_ref"] == target.model_dump(mode="json", exclude_none=True)
        assert datetime.fromisoformat(audit["event_time"]) == history.event_time
        assert datetime.fromisoformat(audit["record_time"]) == history.record_time
        assert "fixture-operator" not in response.text
        assert "tenant_id" not in artifact and tenant not in json.dumps(artifact)
        assert [row["role"] for row in artifact["inputs"]] == [
            "migration.source",
            "migration.target",
        ]
        lineage = get(receipt, "/lineage")
        assert lineage.status_code == 200, lineage.text
        graph = lineage.json()["lineage"]
        assert graph["is_complete"]
        assert {n["manifest_profile_sha256"] for n in graph["nodes"]} == {
            ref.manifest_profile_sha256 for ref in (receipt, source, target)
        }
        current = get(target)
        assert current.status_code == 200, current.text
        assert current.json()["artifact"]["schema_version"] == "2.0"
        assert "migration_history" not in current.json()["artifact"]
        assert get(target, "/lineage").status_code == 200
        for ref in (source, disguised, future):
            for suffix in ("", "/lineage", "/content"):
                assert get(ref, suffix).status_code == 409
        for ref in (receipt, target):
            assert get(ref, selected=False).status_code == 409
            assert get(ref, "/content").status_code == 409
            assert (
                _runtime_api_request(
                    env, client.get, f"/api/v1/lineage/artifact:{ref.artifact_id}"
                ).status_code
                == 409
            )
        for ref in (source, receipt, target):
            impact = _runtime_api_request(
                env,
                client.post,
                "/api/v1/fabric/impact",
                json={"lineage_ids": [f"artifact:{ref.artifact_id}"], "source_contract_ids": []},
            )
            assert impact.status_code == 409, impact.text
            assert impact.json()["code"] == "migration_selected_metadata_required"
            run_id = env["core_run_id"]
            run = _runtime_api_request(
                env,
                client.get,
                f"/api/v1/runs/{run_id}/lineage",
                params={"root_artifact_id": str(ref.artifact_id)},
            )
            assert run.status_code == 409, run.text
            assert run.json()["code"] == "migration_selected_metadata_required"
    finally:
        close_runtime_api_env(env)
