from __future__ import annotations

import asyncio
import hashlib
import tracemalloc
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from starlette.requests import Request

from polisyos.runtime.http import temporary_artifact_egress as egress

if TYPE_CHECKING:
    from starlette.types import Message, Receive, Scope, Send


def test_protected_large_body_keeps_first_frame_by_reference() -> None:
    """Staging must not copy an admitted single-frame immutable response."""
    payload_size = 6 * 1024 * 1024
    payload = b"x" * payload_size
    digest = hashlib.sha256()
    handed_off = 0

    async def emit(scope: Scope, _receive: Receive, send: Send) -> None:
        egress.mark_source_use_delivery(Request(scope), admit=lambda _stack: lambda: None)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": payload, "more_body": False})

    async def capture(message: Message) -> None:
        nonlocal handed_off
        if message["type"] == "http.response.body":
            part = message.get("body", b"")
            digest.update(part)
            handed_off += len(part)

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": "/selected",
        "query_string": b"",
        "headers": [],
        "state": {},
    }
    app = egress.TemporaryArtifactEgressMiddleware(
        emit, chunk_bytes=64 * 1024, staging_bytes=payload_size
    )

    tracemalloc.start()
    try:
        asyncio.run(app(scope, receive, capture))
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert handed_off == payload_size
    assert digest.digest() == hashlib.sha256(payload).digest()
    # The old full-response bytearray staging copy peaked above 6 MiB here.
    assert peak < payload_size // 2


def test_segmented_export_canonical_chunks_match_core_encoding() -> None:
    from datetime import UTC, datetime
    from decimal import Decimal

    from polisyos.core.canon import CanonSpec, to_canonical_bytes
    from polisyos.scientist.evidence.claims.export import (
        ClaimExportAudience,
        ClaimLedgerExport,
        ClaimLedgerExportClaim,
    )
    from polisyos.scientist.publishing.publisher import (
        _canonical_json_sha256,
        _iter_canonical_json_bytes,
    )

    value = {
        "unicode": 'policy "scope"\nабв',
        "nullable": None,
        "values": [Decimal("12.50"), datetime(2026, 12, 28, tzinfo=UTC), 2.5, b"\x00\xff"],
    }
    streamed = b"".join(_iter_canonical_json_bytes(value, chunk_bytes=23))

    assert streamed == to_canonical_bytes(value, CanonSpec(forbid_floats=False))
    claim_export = ClaimLedgerExport(
        run_id="streamed_claims",
        audience=ClaimExportAudience.PUBLIC,
        lifecycle_status="available",
        claims=[
            ClaimLedgerExportClaim(
                claim_id="claim-1",
                text="source-qualified summary",
                claim_type="finding",
                support_status="supported",
                publishability="publishable",
                readiness_level="ready",
                visible=True,
            )
        ],
    )
    claim_bytes = to_canonical_bytes(claim_export, CanonSpec(forbid_floats=False))
    assert (
        _canonical_json_sha256(claim_export, chunk_bytes=23)
        == hashlib.sha256(claim_bytes).hexdigest()
    )


def test_segmented_export_canonical_emitter_keeps_large_string_bounded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.core.canon import CanonSpec, to_canonical_bytes
    from polisyos.scientist.publishing.publisher import _iter_canonical_json_bytes

    case, _ref, export, _profile, _owner_read_limits = _build_segmented_publication(
        tmp_path,
        monkeypatch,
    )
    del case
    large_text = "x" * (6 * 1024 * 1024)
    large_export = type(export).model_validate(
        {
            **export.model_dump(mode="python"),
            "payload": {**export.payload, "large_text": large_text},
        }
    )
    total_bytes = 0
    digest = hashlib.sha256()
    max_chunk = 0

    tracemalloc.start()
    try:
        baseline, _ = tracemalloc.get_traced_memory()
        for chunk in _iter_canonical_json_bytes(large_export, chunk_bytes=64 * 1024):
            total_bytes += len(chunk)
            max_chunk = max(max_chunk, len(chunk))
            digest.update(chunk)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert total_bytes > 6 * 1024 * 1024
    expected = to_canonical_bytes(large_export, CanonSpec(forbid_floats=False))
    assert digest.digest() == hashlib.sha256(expected).digest()
    assert max_chunk == 64 * 1024
    assert peak - baseline < 1024 * 1024


def _build_segmented_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, Any, Any, Any, Any]:
    from polisyos.core.artifacts import (
        PutOptions,
        SegmentedArtifactProfile,
        read_segmented_artifact_metadata,
    )
    from polisyos.core.artifacts.manifest import ProducerInfo
    from polisyos.core.canon import CanonSpec, to_canonical_bytes
    from polisyos.core.run.context import RunContext
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.runtime.http.resource_limits import decision_grade_read_limits
    from polisyos.scientist.governance.continuous.reports import build_validity_report
    from polisyos.scientist.methods.research_dag.models import (
        ResearchDAGArtifact,
        ResearchDAGNode,
        ResearchNodeType,
    )
    from polisyos.scientist.methods.research_dag.persistence import persist_research_dag
    from polisyos.scientist.publishing import (
        OutputAudience,
        compile_decision_grade_export,
        persist_decision_grade_export,
    )
    from polisyos.scientist.publishing.publisher import _iter_canonical_json_bytes
    from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog
    from tests.unit.runtime.http.test_artifact_inspector_api import (
        _put_controlled_authority_profile_view,
    )
    from tests.unit.runtime.http.test_public_export import _TENANT, _build_publication_case

    catalog_root = tmp_path / "catalog"
    catalog_root.mkdir()
    case = _build_publication_case(
        tmp_path,
        monkeypatch,
        build_isolated_candidate_catalog(catalog_root),
        selected_packet=True,
    )
    profile = SegmentedArtifactProfile(
        max_segment_bytes=64 * 1024,
        max_node_bytes=4096,
        max_manifest_bytes=64 * 1024,
        fanout=2,
        max_depth=6,
    )
    with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
        snapshot = case.claim_owner.resolve_current_for_packet(decision_packet_ref=case.packet_ref)
        head = snapshot.current_head_projection
        store = case.context.store
        dag = ResearchDAGArtifact(
            run_id=case.run_id,
            workflow_id="decision-evidence",
            claim_ledger_ref=head.ledger_artifact_ref,
            nodes=[
                ResearchDAGNode(
                    node_id="account",
                    node_type=ResearchNodeType.SYNTHESIS,
                    run_id=case.run_id,
                    producer="test.compiler",
                    summary="Summarize the retained claim.",
                    claim_ids=["snapshot-claim"],
                )
            ],
        )
        export = compile_decision_grade_export(
            run_id=case.run_id,
            audience=OutputAudience.PUBLIC,
            research_dag=dag,
            research_dag_ref=persist_research_dag(store, dag),
            claim_owner=case.claim_owner,
            claim_owner_key=head.owner_key,
            continuous_governance_report=build_validity_report(
                decision_packet_ref=case.packet_ref, monitor_events=[]
            ),
        )
        assert b"".join(
            _iter_canonical_json_bytes(
                export,
                chunk_bytes=profile.max_segment_bytes,
            )
        ) == to_canonical_bytes(export, CanonSpec(forbid_floats=False))
        ref = persist_decision_grade_export(
            store,
            export,
            claim_owner=case.claim_owner,
            claim_owner_key=head.owner_key,
            segmented_profile=profile,
        )
        metadata = read_segmented_artifact_metadata(store, ref, profile=profile)
        original_manifest = store.get_manifest(ref)
        ref, authority_ref = _put_controlled_authority_profile_view(
            store,
            metadata.model_dump(mode="json"),
            boundary_id="current-decision-card",
            kind=ref.kind,
            schema_name="polisyos.core.segmented_artifact.root",
            producer=ProducerInfo(component="test.compiler", version="1"),
            tenant_id=_TENANT,
            cell_id=case.cell_id,
            inputs=tuple(original_manifest.inputs),
        )
        registry_ref = store.put_json(
            {"purpose": "synthetic segmented decision readback"},
            PutOptions(kind="core.registry_bundle", media_type="application/json"),
        )
        run = RunContext.start(
            store=store,
            registry_bundle=registry_ref,
            run_id="segmented-decision-readback",
            tenant_id=_TENANT,
            cell_id=case.cell_id,
        )
        run.add_output(case.packet_ref)
        run.add_output(ref)
        run.add_output(authority_ref)
        run.finalize(status="completed")
        owner_key = head.owner_key
    case.own_artifacts()
    case.context.run_index.refresh(force=True)
    return case, ref, export, profile, (owner_key, decision_grade_read_limits())


def _install_segment_binding(
    client: Any,
    *,
    ref: Any,
    case: Any,
    profile: Any,
    owner: Any,
    read_limits: Any,
) -> None:
    from polisyos.runtime.http.artifact_handoff import DecisionGradeSegmentBinding
    from polisyos.scientist.publishing import OutputAudience

    app = client.app
    app.state.runtime_decision_segment_bindings = {
        (str(ref.artifact_id), ref.manifest_profile_sha256): DecisionGradeSegmentBinding(
            ref=ref,
            owner_key=owner,
            packet_ref=case.packet_ref,
            audience=OutputAudience.PUBLIC,
            segmented_profile=profile,
            read_limits=read_limits,
        )
    }


def test_segmented_decision_export_uses_owner_bound_content_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from polisyos.scientist.publishing import OutputAudience

    case, ref, _export, profile, (owner_key, read_limits) = _build_segmented_publication(
        tmp_path, monkeypatch
    )
    assert ref.manifest_profile_sha256 is not None
    headers = {"Authorization": f"Bearer {case.bearer}"}
    path = f"/api/v1/artifacts/{ref.artifact_id}/content"
    params = {"manifest_profile_sha256": ref.manifest_profile_sha256}
    with case.client() as client:
        _install_segment_binding(
            client, ref=ref, case=case, profile=profile, owner=owner_key, read_limits=read_limits
        )
        response = client.get(path, headers=headers, params=params)
        assert response.status_code == 200, response.text
        projection = response.json()["artifact"]["preview"]
        assert projection["storage"] == "segmented"
        assert set(projection) == {"storage", "current_card"}
        assert projection["current_card"]
        assert "segment_index" not in response.text

        binding_key = (str(ref.artifact_id), ref.manifest_profile_sha256)
        binding = client.app.state.runtime_decision_segment_bindings[binding_key]
        client.app.state.runtime_decision_segment_bindings = {}
        missing = client.get(path, headers=headers, params=params)
        assert missing.status_code == 503
        assert missing.json()["code"] == "decision_grade_segment_binding_unavailable"
        client.app.state.runtime_decision_segment_bindings = {
            binding_key: replace(binding, audience=OutputAudience.MACHINE)
        }
        changed = client.get(path, headers=headers, params=params)
        assert changed.status_code == 403

        raw_content = client.get(
            path,
            headers={**headers, "Accept": "application/octet-stream"},
            params=params,
        )
        raw_download = client.get(
            f"/api/v1/artifacts/{ref.artifact_id}/download",
            headers={**headers, "Accept": "application/octet-stream"},
            params=params,
        )
        assert raw_content.status_code >= 400
        assert raw_download.status_code >= 400
        assert "current_card" not in raw_content.text
        assert "current_card" not in raw_download.text


def test_segmented_decision_export_route_withholds_corrupt_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.core.artifacts import read_segmented_artifact_metadata
    from polisyos.core.security.tenant_context import tenant_scope
    from tests.unit.runtime.http.test_public_export import _TENANT

    case, ref, _export, profile, (owner_key, read_limits) = _build_segmented_publication(
        tmp_path, monkeypatch
    )
    assert ref.manifest_profile_sha256 is not None
    with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
        metadata = read_segmented_artifact_metadata(case.context.store, ref, profile=profile)
        assert metadata.root.node_type == "segment"
        backend = case.context.store._target
        segment_blob = backend._member_path(metadata.root.ref.artifact_id, "blob", None)
        segment_blob.unlink()

    headers = {"Authorization": f"Bearer {case.bearer}"}
    path = f"/api/v1/artifacts/{ref.artifact_id}/content"
    params = {"manifest_profile_sha256": ref.manifest_profile_sha256}
    with case.client() as client:
        _install_segment_binding(
            client, ref=ref, case=case, profile=profile, owner=owner_key, read_limits=read_limits
        )
        response = client.get(path, headers=headers, params=params)
        assert response.status_code >= 400
        assert "current_card" not in response.text
        assert "snapshot-claim" not in response.text
