"""Read translator compliance candidate reports through the scoped artifact API."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from _helpers.runtime_http import (
    _put_fixture_authority_envelope,
    build_runtime_api_env_with_fixture_catalog,
    close_runtime_api_env,
)
from polisyos_tests_runtime_http_conftest import _record_fixture_owner, _runtime_api_request

from polisyos.core.artifacts import (
    ArtifactAuthorityInfo,
    ArtifactRef,
    FileSystemCAS,
    ProducerInfo,
    PutOptions,
    SchemaInfo,
    profile_bound_ref,
)
from polisyos.core.canon import CanonSpec
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.core.security import tenant_scope
from polisyos.runtime.quality.authority import authority_surface_decision
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.policy_design.output import (
    TranslatorComplianceDiagnosticReport,
    load_translator_compliance_diagnostic_report,
)
from tests.unit.scientist.nodes.test_build_policy_output_bundle import (
    _produce_case19_translator_compliance_diagnostic_reports,
)


@pytest.fixture
def runtime_api_env(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[dict[str, object]]:
    """Build the owner-backed runtime API catalog used by artifact reads."""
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


def _put_translator_display_profile(
    store: Any,
    source_ref: ArtifactRef,
    *,
    ordinal: int,
) -> tuple[ArtifactRef, dict[str, object]]:
    """Bind the unchanged report bytes to a test-only, read-and-display profile."""
    original = store.get_bytes(source_ref)
    manifest = store.get_manifest(source_ref)
    if manifest.artifact_schema is None:
        raise AssertionError("translator diagnostic schema missing")
    digest = hashlib.sha256(original).hexdigest()
    payload_ref = f"sha256:{digest}"
    boundary: dict[str, object] = {
        "boundary_id": "translator_compliance_display",
        "subject_ref": payload_ref,
        "subject_kind": source_ref.kind,
        "authoritative_for": ["runtime_closeout_authority", "dashboard_display"],
        "may_not_use_for": [
            "claim_authority",
            "publication",
            "policy_application",
            "decision_promotion",
        ],
        "source_authority": "runtime_api_fixture",
        "posture": "advisory",
        "rule_version_refs": ["policyos.test.translator_compliance.display.v1"],
        "evidence_kind": "derivation",
        "decision_grade": "descriptive_only",
        "known_limits": [
            "Temporary test access permits artifact reading and dashboard display only.",
            "The view does not validate claims or authorize promotion, publication, or action.",
        ],
    }
    envelope_ref = _put_fixture_authority_envelope(
        store,
        boundary,
        producer_version=f"translator-display-{ordinal}-v1",
    )
    authority = ArtifactAuthorityInfo(
        authority_envelope_ref=str(envelope_ref.artifact_id),
        authority_envelope_manifest_profile_sha256=envelope_ref.manifest_profile_sha256,
        diagnostic_event_ref=f"event://tests/runtime-api/translator-display/{ordinal}",
        manifest_ref=f"cas-manifest://{payload_ref}",
        payload_sha256=digest,
    )
    payload = json.loads(original)
    selected = store.put_json(
        payload,
        PutOptions(
            kind=manifest.kind,
            media_type=manifest.media_type,
            schema=SchemaInfo(
                name=manifest.artifact_schema.name,
                version=manifest.artifact_schema.version,
            ),
            producer=ProducerInfo(component="tests.translator_compliance_display", version="1"),
            inputs=list(manifest.inputs or ()),
            authority=authority,
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    if str(selected.artifact_id) != payload_ref:
        raise AssertionError("display profile changed translator diagnostic bytes")
    display_ref = profile_bound_ref(store, selected)
    if store.get_bytes(display_ref) != original:
        raise AssertionError("display profile did not preserve the original report bytes")
    return display_ref, boundary


def test_translator_diagnostic_http_content_and_download_preserve_all_candidate_reports(
    runtime_api_env: dict[str, object],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expose all 37 persisted candidates while keeping the test grant purpose-limited."""
    app = runtime_api_env["app"]
    runtime_context = app.state.runtime_api_ctx
    store = runtime_context.store
    tenant_id = runtime_api_env["tenant_a"]
    cell_id = runtime_api_env["cell_a"]
    client = runtime_api_env["client"]
    assert isinstance(tenant_id, str) and isinstance(cell_id, str)

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        registry_ref = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
        run = RunContext.start(
            store=store,
            registry_bundle=registry_ref,
            run_id="R_test",
            run_dir=tmp_path / "translator-compliance-run",
            tenant_id=tenant_id,
            cell_id=cell_id,
        )
        execution_context = ExecutionContext(
            store=store,
            run=run,
            logger=logging.getLogger("tests.translator_compliance_http"),
        )
        diagnostics = _produce_case19_translator_compliance_diagnostic_reports(
            execution_context, monkeypatch
        )

    assert len(diagnostics) == 37
    reopened = FileSystemCAS(Path(runtime_api_env["cas_root"]))
    source_refs = [ref for ref, _ in diagnostics]
    _record_fixture_owner(
        store,
        *source_refs,
        tenant_id=tenant_id,
        cell_id=cell_id,
        runtime_api_env=runtime_api_env,
    )

    first_ref = source_refs[0]
    restricted = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"/api/v1/artifacts/{first_ref.artifact_id}/content",
        params={"manifest_profile_sha256": first_ref.manifest_profile_sha256},
    )
    assert restricted.status_code == 409, restricted.text
    assert restricted.json()["code"] == "authority_surface_admission_blocked"

    display_refs: list[ArtifactRef] = []
    boundaries: list[dict[str, object]] = []
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        for ordinal, (source_ref, _) in enumerate(diagnostics):
            display_ref, boundary = _put_translator_display_profile(
                store,
                source_ref,
                ordinal=ordinal,
            )
            assert display_ref.artifact_id == source_ref.artifact_id
            assert display_ref.manifest_profile_sha256 != source_ref.manifest_profile_sha256
            display_refs.append(display_ref)
            boundaries.append(boundary)
    _record_fixture_owner(
        store,
        *display_refs,
        tenant_id=tenant_id,
        cell_id=cell_id,
        runtime_api_env=runtime_api_env,
    )

    publication_gate = authority_surface_decision(
        {
            "authority_result": "authority",
            "legacy_path_disposition": "authority_path",
            "authority_boundary": boundaries[0],
        },
        surface="export",
    )
    assert publication_gate.status == "downgraded"
    assert publication_gate.reason == "authority_purpose_forbidden"

    responses: list[dict[str, object]] = []
    for (source_ref, expected_report), display_ref, boundary in zip(
        diagnostics, display_refs, boundaries, strict=True
    ):
        with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
            source_bytes = reopened.get_bytes(source_ref)
            source_manifest = reopened.get_manifest(source_ref)
            restored = load_translator_compliance_diagnostic_report(reopened, source_ref)
        assert source_manifest.kind == "scientist.translator_compliance_diagnostic"
        assert source_manifest.authority is None
        assert restored == expected_report
        assert boundary["authoritative_for"] == [
            "runtime_closeout_authority",
            "dashboard_display",
        ]
        assert "claim_authority" in boundary["may_not_use_for"]
        assert "publication" in boundary["may_not_use_for"]

        params = {
            "manifest_profile_sha256": display_ref.manifest_profile_sha256,
            "max_bytes": 1_000_000,
        }
        artifact_url = f"/api/v1/artifacts/{display_ref.artifact_id}"
        content = _runtime_api_request(
            runtime_api_env,
            client.get,
            f"{artifact_url}/content",
            params=params,
        )
        assert content.status_code == 200, content.text
        content_body = content.json()
        artifact_view = content_body["artifact"]
        preview = artifact_view["preview"]
        assert artifact_view["artifact_id"] == str(display_ref.artifact_id)
        assert artifact_view["manifest_profile_sha256"] == display_ref.manifest_profile_sha256
        assert artifact_view["kind"] == "scientist.translator_compliance_diagnostic"
        # HTTP represents decimal values as strings, including flexible model
        # parameters. Compare the typed wire projections, and separately require
        # the original canonical bytes on both download surfaces below.
        projected = TranslatorComplianceDiagnosticReport.model_validate(preview)
        assert projected.model_dump(mode="json") == expected_report.model_dump(mode="json")

        raw_content = _runtime_api_request(
            runtime_api_env,
            client.get,
            f"{artifact_url}/content",
            headers={"Accept": "application/octet-stream"},
            params=params,
        )
        download = _runtime_api_request(
            runtime_api_env,
            client.get,
            f"{artifact_url}/download",
            headers={"Accept": "application/octet-stream"},
            params={"manifest_profile_sha256": display_ref.manifest_profile_sha256},
        )
        assert raw_content.status_code == 200, raw_content.text
        assert download.status_code == 200, download.text
        assert raw_content.content == source_bytes
        assert download.content == source_bytes
        assert preview["authority_purpose"] == "translator_compliance_diagnostic_only"
        assert preview["promotion_effect"] == "none"
        assert preview["publication_status"] == "not_published"
        responses.append(
            {
                "artifact_id": str(display_ref.artifact_id),
                "manifest_profile_sha256": display_ref.manifest_profile_sha256,
                "outcome": expected_report.outcome,
                "body": content_body,
                "raw_content_sha256": hashlib.sha256(raw_content.content).hexdigest(),
                "download_sha256": hashlib.sha256(download.content).hexdigest(),
                "raw_content_matches_source": raw_content.content == source_bytes,
                "download_matches_source": download.content == source_bytes,
            }
        )

    assert len(responses) == 37
    assert len({response["artifact_id"] for response in responses}) == 37
    assert sum(response["outcome"] == "candidate" for response in responses) == 19
    assert sum(response["outcome"] == "blocked" for response in responses) == 18
    assert all(response["raw_content_matches_source"] for response in responses)
    assert all(response["download_matches_source"] for response in responses)
