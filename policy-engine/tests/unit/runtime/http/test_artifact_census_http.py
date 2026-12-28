"""Profile census is consumed by the actual generic artifact HTTP surface."""

from __future__ import annotations

from typing import Any

import pytest
from polisyos_tests_runtime_http_conftest import _record_fixture_owner, _runtime_api_request

from polisyos.core.artifacts import ArtifactID, PutOptions, artifact_manifest_profile_sha256
from polisyos.runtime.http.routes import artifacts


def test_generic_raw_read_rechecks_profile_census_and_cannot_remove_guard(
    runtime_api_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    client = runtime_api_env["client"]
    store = runtime_api_env["app"].state.runtime_api_ctx.store
    artifact_id = ArtifactID.model_validate(runtime_api_env["quality_artifact_id"])
    manifest = _runtime_api_request(runtime_api_env, store.get_manifest, artifact_id)
    payload = _runtime_api_request(runtime_api_env, store.get_bytes, artifact_id)
    profile = artifact_manifest_profile_sha256(manifest)
    path = f"/api/v1/artifacts/{artifact_id}/content"
    params = {"manifest_profile_sha256": profile}
    headers = {"Accept": "application/octet-stream"}

    positive = _runtime_api_request(
        runtime_api_env, client.get, path, params=params, headers=headers
    )
    assert positive.status_code == 200, positive.text
    assert positive.content == payload

    with monkeypatch.context() as patch:
        patch.setattr(artifacts, "mark_artifact_census", lambda *_args, **_kwargs: None)
        removed = _runtime_api_request(
            runtime_api_env, client.get, path, params=params, headers=headers
        )
    assert removed.status_code == 503, removed.text
    assert removed.json()["code"] == "artifact_handoff_owner_unavailable"
    assert removed.content != payload

    protected = _runtime_api_request(
        runtime_api_env,
        store.put_bytes,
        payload,
        PutOptions(kind="scientist.decision_grade_export", media_type=manifest.media_type),
        return_selected_profile=True,
    )
    assert protected.artifact_id == artifact_id
    assert protected.manifest_profile_sha256 != profile
    _record_fixture_owner(
        store,
        protected,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
        runtime_api_env=runtime_api_env,
    )
    refused = _runtime_api_request(
        runtime_api_env, client.get, path, params=params, headers=headers
    )
    assert refused.status_code == 404, refused.text
    assert refused.json()["code"] == "artifact_not_found"
    assert refused.content != payload
