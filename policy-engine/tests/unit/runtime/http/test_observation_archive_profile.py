from __future__ import annotations

import copy
import hashlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from _helpers.runtime_http import (
    _put_fixture_authority_envelope,
    _record_fixture_owner,
    _runtime_fixture_authority_boundary,
    build_runtime_api_env_with_fixture_catalog,
    close_runtime_api_env,
)
from polisyos_tests_runtime_http_conftest import _runtime_api_request

from polisyos.core.artifacts import (
    ArtifactOwnershipError,
    PutOptions,
    SchemaInfo,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    profile_bound_ref,
    read_core_manifest_profile_bounded,
)
from polisyos.core.artifacts.manifest import (
    ArtifactAuthorityInfo,
    ArtifactRef,
    InputRef,
    ProducerInfo,
)
from polisyos.core.canon import to_canonical_bytes
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.ir.analytics.causal import (
    CausalEffectReport,
    CausalMethod,
    EstimationStatus,
    persist_causal_effect_report,
)


@pytest.fixture
def runtime_api_env(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[dict[str, object]]:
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


def _local_report(archive_profile: dict[str, object]) -> CausalEffectReport:
    return CausalEffectReport(
        method=CausalMethod.DIFFERENCE_IN_DIFFERENCES,
        status=EstimationStatus.INPUT_INVALID,
        status_reason="no control group",
        estimand="ATT",
        confidence_level=None,
        inference_method="none",
        sample_size=16,
        n_treated=4,
        n_control=0,
        pre_periods=2,
        post_periods=2,
        metadata={"s08_local_archive_profile": copy.deepcopy(archive_profile)},
    )


def _persist_local_report(
    store: Any,
    report: CausalEffectReport,
    *,
    tenant_id: str,
    cell_id: str,
) -> ArtifactRef:
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        selected = persist_causal_effect_report(
            ensure_ir_artifact_store(store), report, return_selected_profile=True
        )
    return ArtifactRef.model_validate(selected.model_dump(mode="json"))


def _decision_packet(
    report: CausalEffectReport,
    report_ref: ArtifactRef,
    archive_profile: dict[str, object],
    *,
    memento_id: str,
    point_estimate: object = None,
    identification_authority: object = None,
) -> dict[str, object]:
    causal: dict[str, object] = {
        "report_ref": str(report_ref.artifact_id),
        "point_estimate": point_estimate,
        "method": report.method.value,
        "status": report.status.value,
        "status_reason": report.status_reason,
        "estimand": report.estimand,
        "confidence_interval": report.confidence_interval,
        "inference_method": report.inference_method,
        "diagnostics": [],
    }
    if identification_authority is not None:
        causal["identification_authority"] = identification_authority
    return {
        "memento_id": memento_id,
        "observation_archive_profile": copy.deepcopy(archive_profile),
        "artifacts": {"causal_report_ref": str(report_ref.artifact_id)},
        "causal": causal,
    }


def _persist_local_memento(
    store: Any,
    payload: dict[str, object],
    *,
    inputs: tuple[InputRef, ...],
    memento_id: str,
    tenant_id: str,
    cell_id: str,
) -> tuple[ArtifactRef, ArtifactRef]:
    payload_sha256 = hashlib.sha256(to_canonical_bytes(payload)).hexdigest()
    payload_ref = f"sha256:{payload_sha256}"
    boundary = {
        **_runtime_fixture_authority_boundary(boundary_id=f"boundary://s08-local/{memento_id}"),
        "subject_ref": payload_ref,
        "subject_kind": "scientist.decision_packet",
        "authoritative_for": ["dashboard_display", "runtime_closeout_authority"],
        "may_not_use_for": [
            "claim_authority",
            "coverage",
            "risk_spend",
            "publication",
        ],
        "source_authority": "runtime_api_fixture",
        "posture": "advisory",
        "rule_version_refs": ["policyos.test.observation_archive_profile.v1"],
        "evidence_kind": "derivation",
        "decision_grade": "descriptive_only",
        "known_limits": [
            "synthetic_local_fixture_only",
            "original_archive_n11_not_established",
            "no_positive_coverage_or_risk_spend",
        ],
    }
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        authority_ref = _put_fixture_authority_envelope(
            store,
            boundary,
            producer_version="s08-local-owner-v1",
        )
        authority = ArtifactAuthorityInfo(
            authority_envelope_ref=str(authority_ref.artifact_id),
            authority_envelope_manifest_profile_sha256=(authority_ref.manifest_profile_sha256),
            diagnostic_event_ref=f"event://tests/observation-archive/{memento_id}",
            manifest_ref=f"cas-manifest://{payload_ref}",
            payload_sha256=payload_sha256,
        )
        stored = store.put_json(
            payload,
            PutOptions(
                kind="scientist.decision_packet",
                media_type="application/json",
                schema=SchemaInfo(name="scientist.decision_packet", version="1"),
                producer=ProducerInfo(
                    component="tests.observation_archive_profile",
                    version="1",
                ),
                inputs=list(inputs),
                authority=authority,
            ),
            return_selected_profile=True,
        )
        memento_ref = profile_bound_ref(store, stored)
    return memento_ref, authority_ref


def _content_response(env: dict[str, object], ref: ArtifactRef):
    client = env["client"]
    return _runtime_api_request(
        env,
        client.get,
        f"/api/v1/artifacts/{ref.artifact_id}/content",
        params={"manifest_profile_sha256": ref.manifest_profile_sha256},
    )


def _record_local_owner(
    env: dict[str, object],
    *refs: object,
    tenant_id: str,
    cell_id: str,
) -> None:
    _record_fixture_owner(
        env["app"].state.runtime_api_ctx.store,
        *refs,
        tenant_id=tenant_id,
        cell_id=cell_id,
        runtime_api_env=env,
    )


def test_local_observation_archive_profile_is_persisted_selected_and_fail_closed(
    runtime_api_env: dict[str, object],
) -> None:
    """Prove local N11-shaped custody separately from the unavailable original archive."""
    app = runtime_api_env["app"]
    client = runtime_api_env["client"]
    context = app.state.runtime_api_ctx
    store = context.store
    tenant_a = runtime_api_env["tenant_a"]
    cell_a = runtime_api_env["cell_a"]
    tenant_b = runtime_api_env["tenant_b"]
    # A distinct tenant is sufficient for the foreign-owner control; this runtime fixture
    # deliberately exposes only the shared test cell.
    cell_b = cell_a

    base_profile: dict[str, object] = {
        "scope": "synthetic_local_fixture",
        "original_archive_admitted": False,
        "unit": "persons",
        "edition": "local-edition-1",
        "interval": {"start": "2026-01-01", "end": "2026-06-30"},
        "caveat": "Local fixture only; no measured coverage or risk-spend authority.",
    }
    report = _local_report(base_profile)
    report_ref = _persist_local_report(store, report, tenant_id=tenant_a, cell_id=cell_a)
    report_input = input_ref_from_artifact_ref(
        report_ref,
        role="artifact.causal_report_ref",
    )
    base_payload = _decision_packet(
        report,
        report_ref,
        base_profile,
        memento_id="s08-local-n11-admitted-memento-v1",
    )
    memento_ref, admission_ref = _persist_local_memento(
        store,
        base_payload,
        inputs=(report_input,),
        memento_id="s08-local-n11-admitted-memento-v1",
        tenant_id=tenant_a,
        cell_id=cell_a,
    )
    _record_local_owner(
        runtime_api_env,
        report_ref,
        memento_ref,
        admission_ref,
        tenant_id=tenant_a,
        cell_id=cell_a,
    )

    with tenant_scope(None, tenant_id=tenant_a, cell_id=cell_a):
        persisted_manifest = store.get_manifest(memento_ref)
        assert persisted_manifest.authority is not None
        assert persisted_manifest.authority.authority_envelope_ref == str(admission_ref.artifact_id)
        assert (
            persisted_manifest.authority.authority_envelope_manifest_profile_sha256
            == admission_ref.manifest_profile_sha256
        )
        selected_edges = [
            edge for edge in persisted_manifest.inputs if edge.role == "artifact.causal_report_ref"
        ]
        assert len(selected_edges) == 1
        assert selected_edges[0].artifact_id == report_ref.artifact_id
        assert selected_edges[0].manifest_profile_sha256 == report_ref.manifest_profile_sha256

        manifest_read = read_core_manifest_profile_bounded(
            store,
            memento_ref,
            max_manifest_bytes=1_000_000,
        )
        native_view = context.artifacts.get_content_preview(
            memento_ref.artifact_id,
            manifest=manifest_read.manifest,
            manifest_read=manifest_read,
            can_read_causal_report=lambda source: (
                source.artifact_id == report_ref.artifact_id
                and source.manifest_profile_sha256 == report_ref.manifest_profile_sha256
                and tenant_a in context.run_index.get_artifact_tenants(str(source.artifact_id))
            ),
        )
    assert native_view.decision_packet_preview is not None
    assert native_view.decision_packet_preview.causal_projection_status == "reconciled"
    assert native_view.preview is not None
    assert native_view.preview["observation_archive_profile"] == base_profile

    manifest_response = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"/api/v1/artifacts/{memento_ref.artifact_id}",
        params={"manifest_profile_sha256": memento_ref.manifest_profile_sha256},
    )
    assert manifest_response.status_code == 200, manifest_response.text
    assert (
        manifest_response.json()["artifact"]["manifest_profile_sha256"]
        == memento_ref.manifest_profile_sha256
    )
    baseline_response = _content_response(runtime_api_env, memento_ref)
    assert baseline_response.status_code == 200, baseline_response.text
    baseline = baseline_response.json()["artifact"]
    assert baseline["manifest_profile_sha256"] == memento_ref.manifest_profile_sha256
    assert baseline["decision_packet_preview"]["causal_projection_status"] == "reconciled"
    assert baseline["decision_packet_preview"]["causal"]["report_ref"] == str(
        report_ref.artifact_id
    )
    assert baseline["preview"]["memento_id"] == "s08-local-n11-admitted-memento-v1"
    assert baseline["preview"]["observation_archive_profile"] == base_profile

    lineage_response = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"/api/v1/artifacts/{memento_ref.artifact_id}/lineage",
        params={"manifest_profile_sha256": memento_ref.manifest_profile_sha256},
    )
    assert lineage_response.status_code == 200, lineage_response.text
    lineage = lineage_response.json()["lineage"]
    assert {
        "parent_artifact_id": str(memento_ref.artifact_id),
        "parent_manifest_profile_sha256": memento_ref.manifest_profile_sha256,
        "child_artifact_id": str(report_ref.artifact_id),
        "child_manifest_profile_sha256": report_ref.manifest_profile_sha256,
        "role": "artifact.causal_report_ref",
    } in lineage["edges"]

    # These four fields are raw profile metadata, not causal fields interpreted by the
    # generic inspector. Prove exact readback and non-aliasing, not semantic rejection.
    mutation_values: dict[str, object] = {
        "unit": "person-months",
        "edition": "local-edition-2",
        "interval": {"start": "2026-04-01", "end": "2026-06-30"},
        "caveat": "Changed local caveat control.",
    }
    for field, changed_value in mutation_values.items():
        changed_profile = copy.deepcopy(base_profile)
        changed_profile[field] = changed_value
        changed_report = _local_report(changed_profile)
        changed_report_ref = _persist_local_report(
            store,
            changed_report,
            tenant_id=tenant_a,
            cell_id=cell_a,
        )
        changed_input = input_ref_from_artifact_ref(
            changed_report_ref,
            role="artifact.causal_report_ref",
        )
        changed_payload = _decision_packet(
            changed_report,
            changed_report_ref,
            changed_profile,
            memento_id="s08-local-n11-admitted-memento-v1",
        )
        changed_ref, changed_admission = _persist_local_memento(
            store,
            changed_payload,
            inputs=(changed_input,),
            memento_id="s08-local-n11-admitted-memento-v1",
            tenant_id=tenant_a,
            cell_id=cell_a,
        )
        _record_local_owner(
            runtime_api_env,
            changed_report_ref,
            changed_ref,
            changed_admission,
            tenant_id=tenant_a,
            cell_id=cell_a,
        )

        assert changed_ref.artifact_id != memento_ref.artifact_id
        assert changed_ref.manifest_profile_sha256 != memento_ref.manifest_profile_sha256
        changed_response = _content_response(runtime_api_env, changed_ref)
        assert changed_response.status_code == 200, changed_response.text
        changed_artifact = changed_response.json()["artifact"]
        assert changed_artifact["manifest_profile_sha256"] == changed_ref.manifest_profile_sha256
        assert changed_artifact["preview"]["observation_archive_profile"] == changed_profile
        assert changed_artifact["decision_packet_preview"]["causal_projection_status"] == (
            "reconciled"
        )

        cross_profile = _runtime_api_request(
            runtime_api_env,
            client.get,
            f"/api/v1/artifacts/{memento_ref.artifact_id}/content",
            params={"manifest_profile_sha256": changed_ref.manifest_profile_sha256},
        )
        assert cross_profile.status_code == 404, cross_profile.text
        assert cross_profile.json()["code"] == "artifact_manifest_profile_not_found"

    unchanged_original = _content_response(runtime_api_env, memento_ref)
    assert unchanged_original.status_code == 200, unchanged_original.text
    assert (
        unchanged_original.json()["artifact"]["preview"]["observation_archive_profile"]
        == base_profile
    )

    # A declared but unbound source, a fabricated number, and a causal-authority marker
    # each keep the typed causal projection unavailable through the same reader.
    semantic_negatives = [
        ("unknown-number", {"point_estimate": 0}),
        ("false-causal-authority", {"identification_authority": True}),
        ("source-removed", {"remove_report_input": True}),
    ]
    for label, mutation in semantic_negatives:
        payload = _decision_packet(
            report,
            report_ref,
            base_profile,
            memento_id=f"s08-local-n11-{label}-v1",
            point_estimate=mutation.get("point_estimate"),
            identification_authority=mutation.get("identification_authority"),
        )
        inputs = () if mutation.get("remove_report_input") else (report_input,)
        negative_ref, negative_admission = _persist_local_memento(
            store,
            payload,
            inputs=inputs,
            memento_id=f"s08-local-n11-{label}-v1",
            tenant_id=tenant_a,
            cell_id=cell_a,
        )
        _record_local_owner(
            runtime_api_env,
            negative_ref,
            negative_admission,
            tenant_id=tenant_a,
            cell_id=cell_a,
        )
        response = _content_response(runtime_api_env, negative_ref)
        assert response.status_code == 200, response.text
        sidecar = response.json()["artifact"]["decision_packet_preview"]
        assert sidecar["causal_projection_status"] == "not_established", label
        assert sidecar["causal"] is None, label

    foreign_profile = {**base_profile, "source_owner": "tenant_b"}
    foreign_report = _local_report(foreign_profile)
    foreign_report_ref = _persist_local_report(
        store,
        foreign_report,
        tenant_id=tenant_b,
        cell_id=cell_b,
    )
    _record_local_owner(
        runtime_api_env,
        foreign_report_ref,
        tenant_id=tenant_b,
        cell_id=cell_b,
    )
    foreign_content = _content_response(runtime_api_env, foreign_report_ref)
    assert foreign_content.status_code == 403, foreign_content.text
    assert foreign_content.json()["code"] == "artifact_tenant_mismatch"

    foreign_input = input_ref_from_artifact_ref(
        foreign_report_ref,
        role="artifact.causal_report_ref",
    )
    foreign_payload = _decision_packet(
        foreign_report,
        foreign_report_ref,
        foreign_profile,
        memento_id="s08-local-n11-foreign-report-v1",
    )
    with pytest.raises(
        ArtifactOwnershipError,
        match=r"write input:artifact\.causal_report_ref",
    ):
        _persist_local_memento(
            store,
            foreign_payload,
            inputs=(foreign_input,),
            memento_id="s08-local-n11-foreign-report-v1",
            tenant_id=tenant_a,
            cell_id=cell_a,
        )

    # The writer will not admit a foreign report edge. Separately exercise the reader
    # with a persisted same-tenant packet whose body names report B while its selected
    # manifest is attached to report A; the reader must reject that causal projection.
    report_b_profile = {**base_profile, "fixture_source": "same-tenant-report-b"}
    report_b = _local_report(report_b_profile)
    report_b_ref = _persist_local_report(store, report_b, tenant_id=tenant_a, cell_id=cell_a)
    _record_local_owner(
        runtime_api_env,
        report_b_ref,
        tenant_id=tenant_a,
        cell_id=cell_a,
    )
    wrong_link_payload = _decision_packet(
        report_b,
        report_b_ref,
        report_b_profile,
        memento_id="s08-local-n11-wrong-linked-report-v1",
    )
    wrong_link_ref, wrong_link_admission = _persist_local_memento(
        store,
        wrong_link_payload,
        inputs=(report_input,),
        memento_id="s08-local-n11-wrong-linked-report-v1",
        tenant_id=tenant_a,
        cell_id=cell_a,
    )
    _record_local_owner(
        runtime_api_env,
        wrong_link_ref,
        wrong_link_admission,
        tenant_id=tenant_a,
        cell_id=cell_a,
    )
    wrong_link_response = _content_response(runtime_api_env, wrong_link_ref)
    assert wrong_link_response.status_code == 200, wrong_link_response.text
    wrong_link_sidecar = wrong_link_response.json()["artifact"]["decision_packet_preview"]
    assert wrong_link_sidecar["causal_projection_status"] == "not_established"
    assert wrong_link_sidecar["causal"] is None
