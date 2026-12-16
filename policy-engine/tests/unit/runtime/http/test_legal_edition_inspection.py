"""Exercise edition history gaps through the artifact HTTP reader and export."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from _helpers.runtime_http import (
    build_runtime_api_env_with_fixture_catalog,
    close_runtime_api_env,
)
from polisyos_tests_runtime_http_conftest import _record_fixture_owner, _runtime_api_request

from polisyos.core.artifacts import (
    FileSystemCAS,
    ProducerInfo,
    artifact_ref_identity_key,
)
from polisyos.core.security import tenant_scope
from polisyos.lex.legal_evaluation.edition_comparison import (
    LegalEditionBranch,
    LegalEditionComparisonRequest,
    compare_legal_editions,
    read_legal_edition_comparison,
)
from polisyos.lex.normpack.corpus_review import execute_legal_corpus_review
from tests.integration.lex_ir_foundry.test_legal_edition_comparison import (
    _cases,
    _pack,
    _review_request,
    _source,
    _versions,
)
from tests.unit.runtime.http.test_artifact_inspector_api import (
    _put_controlled_authority_profile_view,
)


@pytest.fixture
def runtime_api_env(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[dict[str, object]]:
    """Build the real, controlled catalog required by artifact-inspector requests."""
    project_root = pytestconfig.rootpath.resolve(strict=True)
    env = build_runtime_api_env_with_fixture_catalog(
        tmp_path,
        include_test_client=True,
        app_kwargs={"repo_root": project_root},
        monkeypatch=monkeypatch,
    )
    try:
        yield env
    finally:
        close_runtime_api_env(env)


def test_legal_edition_content_and_download_keep_current_history_and_effect_distinct(
    runtime_api_env: dict[str, object], tmp_path: Path
) -> None:
    """Expose the persisted current decision, history gap, and effect limits after reopen."""
    runtime_context = runtime_api_env["app"].state.runtime_api_ctx
    store = runtime_context.store
    tenant_id = runtime_api_env["tenant_a"]
    cell_id = runtime_api_env["cell_a"]
    assert isinstance(tenant_id, str) and isinstance(cell_id, str)

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        source = _source(tmp_path / "legal-source")
        source.store = store
        versions = _versions(source)
        review = _review_request(source, versions, "proposed")
        missing_history_refs = {
            artifact_ref_identity_key(versions[name].relation_ref)
            for name in ("baseline-en", "baseline-fr")
        }
        history_limited_review = review.model_copy(
            update={
                "relation_refs": tuple(
                    ref
                    for ref in review.relation_refs
                    if artifact_ref_identity_key(ref) not in missing_history_refs
                )
            }
        )
        corpus_ref = execute_legal_corpus_review(store, history_limited_review, trust=source.trust)
        strict = LegalEditionBranch(
            branch_id="strict",
            baseline_pack_ref=_pack(source, versions, "strict", "baseline", "fields <= 3"),
            proposed_pack_ref=_pack(source, versions, "strict", "proposed", "fields < 3"),
        )
        inclusive = LegalEditionBranch(
            branch_id="inclusive",
            baseline_pack_ref=_pack(source, versions, "inclusive", "baseline", "fields <= 3"),
            proposed_pack_ref=_pack(source, versions, "inclusive", "proposed", "fields <= 3"),
        )
        cases = tuple(case for case in _cases() if case.case_id in {"boundary", "below"})
        comparison_ref = compare_legal_editions(
            store,
            LegalEditionComparisonRequest(
                corpus_ref=corpus_ref,
                branches=(strict, inclusive),
                cases=cases,
            ),
            trust=source.trust,
        )
        assert comparison_ref.manifest_profile_sha256 is not None
        _record_fixture_owner(
            store,
            comparison_ref,
            tenant_id=tenant_id,
            cell_id=cell_id,
            runtime_api_env=runtime_api_env,
        )

        reopened = read_legal_edition_comparison(
            FileSystemCAS(Path(runtime_api_env["cas_root"])),
            comparison_ref,
            trust=source.trust,
        )
    reopened_rows = {row.case_id: row for row in reopened.rows if row.branch_id == "strict"}
    boundary = reopened_rows["boundary"]
    assert boundary.effective_edition == "proposed"
    assert boundary.baseline.status == "candidate_compliant"
    assert boundary.proposed.status == "candidate_blocked"
    assert boundary.proposed.findings
    assert boundary.candidate_disposition == "candidate_blocked"
    assert boundary.source_coverage == "complete_candidate"
    assert boundary.open_source_requirements == ()
    assert boundary.history_coverage == "limited"
    assert boundary.history_limitations
    assert boundary.effect_assessment == "conditional"
    assert not boundary.changed_action_sets
    assert boundary.observed_changed_action_sets == ("allowed", "forbidden")
    assert set(boundary.history_limitations) <= set(boundary.effect_limitations)

    neutral = reopened_rows["below"]
    assert neutral.baseline.status == neutral.proposed.status == "candidate_compliant"
    assert neutral.candidate_disposition == "candidate_compliant"
    assert neutral.source_coverage == "complete_candidate"
    assert neutral.history_coverage == "limited"
    assert neutral.effect_assessment == "conditional"
    assert not neutral.changed_action_sets and not neutral.observed_changed_action_sets
    assert neutral.effect_limitations

    client = runtime_api_env["client"]
    artifact_url = f"/api/v1/artifacts/{comparison_ref.artifact_id}"
    params = {"manifest_profile_sha256": comparison_ref.manifest_profile_sha256}
    # The comparison proves no right to distribute it. Bind a separate
    # display-only fixture profile to the exact, unchanged owner bytes.
    restricted = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"{artifact_url}/content",
        params=params,
    )
    assert restricted.status_code == 409, restricted.text
    assert restricted.json()["code"] == "authority_surface_admission_blocked"
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        original = store.get_bytes(comparison_ref)
        manifest = store.get_manifest(comparison_ref)
        display, envelope = _put_controlled_authority_profile_view(
            store,
            json.loads(original),
            boundary_id="legal-edition-display",
            kind=comparison_ref.kind,
            schema_name=manifest.artifact_schema.name,
            producer=ProducerInfo(component="tests.legal_edition_display", version="1"),
            tenant_id=tenant_id,
            cell_id=cell_id,
            inputs=tuple(manifest.inputs or ()),
        )
        assert display.artifact_id == comparison_ref.artifact_id
        assert display.manifest_profile_sha256 != comparison_ref.manifest_profile_sha256
        assert store.get_bytes(display) == original
        _record_fixture_owner(
            store,
            display,
            envelope,
            tenant_id=tenant_id,
            cell_id=cell_id,
            runtime_api_env=runtime_api_env,
        )
    params = {"manifest_profile_sha256": display.manifest_profile_sha256}
    content = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"{artifact_url}/content",
        params={**params, "max_bytes": 1_000_000},
    )
    assert content.status_code == 200, content.text
    body = content.json()
    preview = body["artifact"]["preview"]
    assert preview["schema_version"] == reopened.schema_version
    assert preview["rule_version"] == reopened.rule_version
    assert preview["rows"] == [row.model_dump(mode="json") for row in reopened.rows]
    api_rows = {row["case_id"]: row for row in preview["rows"] if row["branch_id"] == "strict"}
    assert api_rows["boundary"]["candidate_disposition"] == "candidate_blocked"
    assert api_rows["boundary"]["history_coverage"] == "limited"
    assert api_rows["boundary"]["effect_assessment"] == "conditional"
    assert api_rows["boundary"]["proposed"]["findings"]
    assert api_rows["below"]["effect_assessment"] == "conditional"
    assert api_rows["below"]["observed_changed_action_sets"] == []

    expected_bytes = original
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
        params=params,
    )
    assert raw_content.status_code == 200, raw_content.text
    assert download.status_code == 200, download.text
    assert raw_content.content == expected_bytes
    assert download.content == expected_bytes
