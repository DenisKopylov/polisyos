from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path

import pytest
from _helpers.runtime_http import (
    _put_fixture_authority_envelope,
    _record_fixture_owner,
    _runtime_api_request,
    _runtime_fixture_authority_boundary,
    build_runtime_api_env_with_fixture_catalog,
    close_runtime_api_env,
)
from polisyos.core.artifacts.manifest import (
    ArtifactAuthorityInfo,
    ArtifactRef,
    SchemaInfo,
)
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec, from_canonical_bytes, to_canonical_bytes
from polisyos.core.contracts.foundry import Metrics
from polisyos.core.security.tenant_context import tenant_scope


@pytest.fixture
def runtime_api_env(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[dict[str, object]]:
    """Use the stock runtime API with its owned, isolated fixture catalog."""
    env = build_runtime_api_env_with_fixture_catalog(
        tmp_path,
        include_test_client=True,
        app_kwargs={"repo_root": pytestconfig.rootpath.resolve(strict=True)},
        monkeypatch=monkeypatch,
    )
    try:
        yield env
    finally:
        close_runtime_api_env(env)


def _put_selected_metrics(
    store: FileSystemCAS,
    metrics: Metrics,
    *,
    tenant_id: str,
    cell_id: str,
) -> tuple[ArtifactRef, ArtifactRef]:
    """Persist real Foundry metrics bytes with the stock scoped fixture admission."""
    payload_bytes = to_canonical_bytes(metrics, CanonSpec(forbid_floats=False))
    payload_sha256 = hashlib.sha256(payload_bytes).hexdigest()
    payload_ref = f"sha256:{payload_sha256}"
    boundary = {
        **_runtime_fixture_authority_boundary(
            boundary_id="boundary-foundry-metrics-download-precision"
        ),
        "subject_ref": payload_ref,
        "subject_kind": Metrics.ARTIFACT_KIND,
    }

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        envelope_ref = _put_fixture_authority_envelope(
            store,
            boundary,
            producer_version="foundry-metrics-download-precision-v1",
        )
        metrics_ref = store.put_json(
            metrics,
            PutOptions(
                kind=Metrics.ARTIFACT_KIND,
                media_type=Metrics.ARTIFACT_MEDIA_TYPE,
                schema=SchemaInfo(
                    name=Metrics.ARTIFACT_SCHEMA_NAME,
                    version=Metrics.ARTIFACT_SCHEMA_VERSION,
                ),
                authority=ArtifactAuthorityInfo(
                    authority_envelope_ref=str(envelope_ref.artifact_id),
                    authority_envelope_manifest_profile_sha256=(
                        envelope_ref.manifest_profile_sha256
                    ),
                    diagnostic_event_ref="event://tests/runtime-api/foundry-metrics-download",
                    manifest_ref=f"cas-manifest://{payload_ref}",
                    payload_sha256=payload_sha256,
                ),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )

    assert str(metrics_ref.artifact_id) == payload_ref
    assert metrics_ref.manifest_profile_sha256 is not None
    return metrics_ref, envelope_ref


def test_selected_foundry_metrics_download_preserves_precision_in_file(
    runtime_api_env: dict[str, object],
    tmp_path: Path,
) -> None:
    """The downloaded physical file retains exact Foundry float values and refuses bad refs."""
    client = runtime_api_env["client"]
    store = runtime_api_env["app"].state.runtime_api_ctx.store
    metrics = Metrics(
        values={
            "small_positive": 0.00003,
            "measured_zero": 0.0,
            "small_negative": -0.00003,
            "interval_lower": -1_000_000.0,
            "interval_upper": 1_000_000.0,
        },
        notes=["Interval endpoints are separate from the point estimate."],
    )
    selected_ref, envelope_ref = _put_selected_metrics(
        store,
        metrics,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    assert selected_ref.manifest_profile_sha256 is not None
    _record_fixture_owner(
        store,
        envelope_ref,
        selected_ref,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
        runtime_api_env=runtime_api_env,
    )

    artifact_url = f"/api/v1/artifacts/{selected_ref.artifact_id}/download"
    selected_response = _runtime_api_request(
        runtime_api_env,
        client.get,
        artifact_url,
        params={"manifest_profile_sha256": selected_ref.manifest_profile_sha256},
        headers={"Accept": "application/octet-stream"},
    )

    assert selected_response.status_code == 200, selected_response.text
    assert selected_response.headers["content-type"] == "application/json"
    cas_bytes = _runtime_api_request(runtime_api_env, store.get_bytes, selected_ref)
    downloaded_path = tmp_path / "foundry-metrics-download.json"
    downloaded_path.write_bytes(selected_response.content)
    downloaded_bytes = downloaded_path.read_bytes()
    assert selected_response.content == cas_bytes == downloaded_bytes

    readback = Metrics.model_validate(from_canonical_bytes(downloaded_bytes))
    for metric_id in (
        "small_positive",
        "measured_zero",
        "small_negative",
        "interval_lower",
        "interval_upper",
    ):
        assert float(readback.values[metric_id]).hex() == float(metrics.values[metric_id]).hex()

    wrong_profile = "sha256:" + "f" * 64
    assert wrong_profile != selected_ref.manifest_profile_sha256
    wrong_profile_response = _runtime_api_request(
        runtime_api_env,
        client.get,
        artifact_url,
        params={"manifest_profile_sha256": wrong_profile},
        headers={"Accept": "application/octet-stream"},
    )
    assert wrong_profile_response.status_code == 404
    assert wrong_profile_response.json()["code"] == "artifact_manifest_profile_not_found"

    blob_path, _ = store._paths(selected_ref.artifact_id)
    removed_blob = tmp_path / "quarantined-foundry-metrics.blob"
    blob_path.replace(removed_blob)
    try:
        removed_response = _runtime_api_request(
            runtime_api_env,
            client.get,
            artifact_url,
            params={"manifest_profile_sha256": selected_ref.manifest_profile_sha256},
            headers={"Accept": "application/octet-stream"},
        )
        assert removed_response.status_code == 404
        assert removed_response.json()["code"] == "artifact_not_found"
        assert removed_blob.read_bytes() == cas_bytes
    finally:
        removed_blob.replace(blob_path)
