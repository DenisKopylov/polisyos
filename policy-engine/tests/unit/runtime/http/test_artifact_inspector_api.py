from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from _helpers.runtime_http import (
    _put_fixture_authority_envelope,
    _runtime_fixture_authority_boundary,
    build_runtime_api_env_with_fixture_catalog,
    close_runtime_api_env,
)
from polisyos_tests_runtime_http_conftest import (
    _record_fixture_owner,
    _runtime_api_request,
)
from pydantic import ValidationError

import polisyos.runtime.http.routes.artifacts as artifact_routes
import polisyos.runtime.http.services.artifact_inspector as inspector_module
from polisyos.core.artifacts import (
    PutOptions,
    SchemaInfo,
    artifact_manifest_profile_sha256,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    profile_bound_ref,
)
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import (
    ArtifactAuthorityInfo,
    ArtifactRef,
    InputRef,
    ProducerInfo,
)
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.contracts import AgentPipelineCostEvent
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.ir.analytics.causal import (
    CausalEffectReport,
    CausalMethod,
    EstimationStatus,
    persist_causal_effect_report,
)
from polisyos.pdc import AuthorityBoundary
from polisyos.runtime.http.resource_limits import decision_grade_read_limits
from polisyos.runtime.quality.authority import authority_surface_decision
from polisyos.runtime.quality.evaluation_safety import (
    EvalSafetyAuthoritySurfacePacket,
    EvalSafetyCertificate,
    EvalSafetyMetricsProjection,
    EvalSafetySurfaceDisposition,
    evaluation_safety_metrics_projection_identity,
)
from polisyos.scientist.methods.autotune.models import (
    BenchmarkEvaluation,
    BenchmarkEvaluationAttempt,
    BenchmarkExecutionAccounting,
    BenchmarkSplit,
    BenchmarkSplitManifest,
    BenchmarkSuite,
    MutationArtifact,
    persist_benchmark_evaluation,
    persist_benchmark_suite,
    persist_mutation_artifact,
    persist_split_manifest,
    read_benchmark_evaluation,
)


@pytest.fixture
def runtime_api_env(
    tmp_path: Path,
    pytestconfig: pytest.Config,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[dict[str, object]]:
    """Use a complete owner-built temporary catalog for artifact-inspector requests."""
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


def test_artifact_inspector_fixture_reads_its_selected_catalog(runtime_api_env) -> None:
    service = runtime_api_env["app"].state._control_service
    selection = service._catalog_source_selection
    graph = service._retrieval._dataset_catalog
    assert selection is not None
    owner_root = selection.source_owner_root
    assert owner_root is not None
    assert selection.snapshot_root.resolve().is_relative_to(owner_root.resolve())
    assert graph is not None
    database_path = selection.snapshot_root / "datasets" / "graph" / "dataset_catalog.duckdb"
    assert database_path.is_file()
    assert graph.database_path.resolve() == database_path.resolve()
    source_identity = graph.read_source_identity[0]
    assert source_identity.source_path == str(database_path.resolve())
    assert source_identity.byte_size > 0
    from polisyos.runtime.quality.substrate_registry import (
        build_substrate_registry_from_existing_catalogs,
        catalog_serving_source_scope,
    )

    with catalog_serving_source_scope(service._catalog_serving_source):
        registry = build_substrate_registry_from_existing_catalogs(service._repo_root)
    assert any("production_data/manifest.json" in ref for ref in registry.source_catalog_refs)


def test_artifact_inspector_fixture_fails_closed_when_owned_l5_input_is_missing(
    runtime_api_env,
) -> None:
    from polisyos.runtime.quality.substrate_registry import (
        SubstrateRegistryError,
        build_substrate_registry_from_existing_catalogs,
        catalog_serving_source_scope,
        default_substrate_catalog_paths,
    )

    service = runtime_api_env["app"].state._control_service
    selection = service._catalog_source_selection
    assert selection is not None and selection.source_owner_root is not None
    paths = default_substrate_catalog_paths(
        service._repo_root,
        source_owner_root=selection.source_owner_root,
    )
    paths.measurement_registry_path.unlink()
    with (
        catalog_serving_source_scope(service._catalog_serving_source),
        pytest.raises(SubstrateRegistryError, match="substrate_catalog_missing"),
    ):
        build_substrate_registry_from_existing_catalogs(service._repo_root)


def _put_controlled_authority_profile_view(
    store: Any,
    payload: object,
    *,
    boundary_id: str,
    kind: str,
    schema_name: str,
    producer: ProducerInfo,
    tenant_id: str,
    cell_id: str,
    inputs: tuple[InputRef, ...] = (),
    schema_version: str = "1",
) -> tuple[ArtifactRef, ArtifactRef]:
    """Persist one profile view with the existing scoped HTTP fixture producer."""

    payload_bytes = to_canonical_bytes(payload)
    payload_sha256 = hashlib.sha256(payload_bytes).hexdigest()
    payload_ref = f"sha256:{payload_sha256}"
    boundary = {
        **_runtime_fixture_authority_boundary(boundary_id=boundary_id),
        "subject_ref": payload_ref,
        "subject_kind": kind,
    }
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        envelope_ref = _put_fixture_authority_envelope(
            store,
            boundary,
            producer_version="profile-qualified-view-v1",
        )
        authority = ArtifactAuthorityInfo(
            authority_envelope_ref=str(envelope_ref.artifact_id),
            authority_envelope_manifest_profile_sha256=envelope_ref.manifest_profile_sha256,
            diagnostic_event_ref=f"event://tests/runtime-api/{boundary_id}",
            manifest_ref=f"cas-manifest://{payload_ref}",
            payload_sha256=payload_sha256,
        )
        ref = store.put_json(
            payload,
            PutOptions(
                kind=kind,
                media_type="application/json",
                schema=SchemaInfo(name=schema_name, version=schema_version),
                producer=producer,
                inputs=list(inputs),
                authority=authority,
            ),
            return_selected_profile=True,
        )
        assert str(ref.artifact_id) == payload_ref
        return profile_bound_ref(store, ref), envelope_ref


def _publication_catalog_source(tmp_path: Path) -> Any:
    """Build the isolated Catalog required by the publication HTTP fixture."""
    from tests._helpers.candidate_cycle_source_profile import build_isolated_candidate_catalog

    root = tmp_path / "publication-catalog"
    root.mkdir()
    return build_isolated_candidate_catalog(root)


def test_decision_export_reopens_against_live_packet_and_claim_owners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retained valid export and ETag cannot outlive the selected packet."""
    from polisyos.core.contracts.decision_validity import (
        DecisionTriggerRecord,
        DecisionTriggerType,
        DecisionValidityStatus,
    )
    from polisyos.scientist.governance.continuous.reports import build_validity_report
    from polisyos.scientist.methods.research_dag.models import (
        ResearchDAGArtifact,
        ResearchDAGNode,
        ResearchNodeType,
    )
    from polisyos.scientist.methods.research_dag.persistence import persist_research_dag
    from polisyos.scientist.publishing import (
        OutputAudience,
        apply_current_decision_grade_export,
        compile_decision_grade_export,
        decision_grade_export_current_card_from_snapshot,
        decision_grade_export_inputs,
        persist_decision_grade_export,
    )
    from tests.unit.runtime.http.test_public_export import (
        _TENANT,
        _build_publication_case,
    )

    case = _build_publication_case(
        tmp_path,
        monkeypatch,
        _publication_catalog_source(tmp_path),
        selected_packet=True,
        selected_profile_evidence=True,
    )
    packet = case.packet_ref
    assert packet.manifest_profile_sha256 is not None
    store = case.context.store
    with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
        current = case.claim_owner.resolve_current_for_packet(decision_packet_ref=packet)
        head = current.current_head_projection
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
                decision_packet_ref=packet, monitor_events=[]
            ),
        )
        saved = persist_decision_grade_export(
            store, export, claim_owner=case.claim_owner, claim_owner_key=head.owner_key
        )
        # Display permission is separate from the two owners of current validity.
        ref, envelope = _put_controlled_authority_profile_view(
            store,
            export.model_dump(mode="json"),
            boundary_id="current-decision-card",
            kind=saved.kind,
            schema_name="polisyos.scientist.DecisionGradeExport",
            schema_version="1.1",
            producer=ProducerInfo(component="test.compiler", version="1"),
            tenant_id=_TENANT,
            cell_id=case.cell_id,
            inputs=tuple(decision_grade_export_inputs(export)),
        )
        assert ref.artifact_id == saved.artifact_id
        registry = store.put_json(
            {"fixture": "export-inspection"},
            PutOptions(kind="core.registry_bundle", media_type="application/json"),
        )
        run = RunContext.start(
            store=store,
            registry_bundle=registry,
            run_id="readback",
            tenant_id=_TENANT,
            cell_id=case.cell_id,
        )
        run.add_output(ref)
        run.add_output(envelope)
        run.finalize(status="completed")
        case.own_artifacts()
        case.context.run_index.refresh(force=True)

    responses = {}
    archive_reads = {}
    markdown = {}
    url = f"/api/v1/artifacts/{ref.artifact_id}/content"
    headers = {"Authorization": f"Bearer {case.bearer}"}
    with case.client() as client:
        for stage, expected in (
            ("valid", None),
            ("warning", DecisionValidityStatus.WARNING),
            ("stale", DecisionValidityStatus.STALE),
            ("review_required", DecisionValidityStatus.REQUIRES_HUMAN_REVIEW),
            ("withdrawn", DecisionValidityStatus.WITHDRAWN),
        ):
            with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
                if expected is not None:
                    evaluation = case.decision_validity.mark_packet_trigger(
                        packet_ref=str(packet.artifact_id),
                        trigger=DecisionTriggerRecord(
                            trigger_type=DecisionTriggerType.SOURCE_INVALIDATION,
                            status=expected,
                            reason=f"retained source now {stage}",
                        ),
                    )
                    assert evaluation.status == expected
                historical_status, projected = apply_current_decision_grade_export(
                    store,
                    ref,
                    audience=OutputAudience.PUBLIC,
                    claim_owner=case.claim_owner,
                    claim_owner_key=head.owner_key,
                    read_limits=decision_grade_read_limits(),
                    expected_packet_ref=packet,
                    apply=lambda export, current_head, claim_export: (
                        export.payload["continuous_governance"]["status"],
                        decision_grade_export_current_card_from_snapshot(
                            export,
                            head=current_head,
                            claim_export=claim_export,
                            validity=case.decision_validity,
                            selected_packet_ref=packet,
                            can_read_packet=lambda target: target == str(packet.artifact_id),
                        ),
                    ),
                )
                assert historical_status == "valid"
                markdown[stage] = projected.render_markdown()
                assert projected.decision_status == stage, projected.to_dict()
                assert stage in markdown[stage]
            response = client.get(
                url,
                headers=headers,
                params={"manifest_profile_sha256": ref.manifest_profile_sha256},
            )
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "no-store"
            headers["If-None-Match"] = response.headers["etag"]
            body = response.json()
            card = body["artifact"]["preview"]["current_card"]
            assert card["decision_status"] == stage
            assert card["source_hash"] == projected.source_hash
            assert card["decision_version"] == projected.decision_version
            assert card["decision_can_authorize_action"] is False
            assert card["verdict"] == ("APPROVE" if stage == "valid" else "REVIEW"), card
            assert (
                card["decision_suitability"]
                == {
                    "valid": "admissible",
                    "warning": "limited",
                    "stale": "limited",
                    "review_required": "limited",
                    "withdrawn": "blocked",
                }[stage]
            )
            assert card["decision_next_step"] == projected.decision_next_step
            assert projected.decision_next_step in markdown[stage]
            assert card["decision_warnings"] == list(projected.decision_warnings)
            if stage != "valid":
                assert f"current_packet={stage}" in card["decision_warnings"]
                assert (
                    card["decision_version"]
                    == responses["valid"]["artifact"]["preview"]["current_card"]["decision_version"]
                )
            responses[stage] = body
            repeat = client.get(
                url,
                headers=headers,
                params={"manifest_profile_sha256": ref.manifest_profile_sha256},
            )
            assert repeat.status_code == 200
            assert repeat.headers["etag"] == response.headers["etag"]
            assert repeat.json()["artifact"]["preview"]["current_card"] == card
            if stage == "valid":
                sibling_ref, source_ref = current.ledger.current_claims[0].evidence_refs
                assert sibling_ref.artifact_id == source_ref.artifact_id
                assert source_ref.manifest_profile_sha256 != sibling_ref.manifest_profile_sha256
                with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
                    blob, _ = store._paths(source_ref.artifact_id)
                    profile = store._manifest_path_for_ref(
                        source_ref.artifact_id, source_ref.manifest_profile_sha256
                    )
                for damage, member in (("selected_profile", profile), ("blob", blob)):
                    assert member.resolve().is_relative_to(tmp_path.resolve())
                    assert member.stat().st_nlink == 1
                    saved_source = member.rename(tmp_path / "held-evidence")
                    try:
                        # Keep packet, verifier receipt, saved export, and request ETag unchanged.
                        if damage == "selected_profile":
                            with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
                                assert store.verify(sibling_ref).ok
                        lost = client.get(
                            url,
                            headers=headers,
                            params={"manifest_profile_sha256": ref.manifest_profile_sha256},
                        )
                        assert lost.status_code == 409, lost.text
                        assert lost.json()["code"] == "decision_card_export_invalid"
                        assert "artifact" not in lost.json()
                    finally:
                        saved_source.replace(member)
                    recovered = client.get(
                        url,
                        headers=headers,
                        params={"manifest_profile_sha256": ref.manifest_profile_sha256},
                    )
                    assert recovered.json()["artifact"]["preview"]["current_card"] == card
            for path in ("content", "download"):
                archive = client.get(
                    f"/api/v1/artifacts/{ref.artifact_id}/{path}",
                    headers={**headers, "Accept": "application/octet-stream", "If-None-Match": "*"},
                    params={"manifest_profile_sha256": ref.manifest_profile_sha256},
                )
                assert archive.status_code == 200, archive.text
                assert archive.headers["cache-control"] == "no-store"
                assert archive.headers["x-policyos-decision-scope"] == "historical-only"
                assert "historical-only-" in archive.headers["content-disposition"]
                assert "etag" not in archive.headers
                assert archive.json() == export.model_dump(mode="json")
                archive_reads[f"{stage}/{path}"] = (
                    archive.status_code,
                    archive.headers["x-policyos-decision-scope"],
                    archive.headers["content-disposition"],
                )
        assert len(
            {v["artifact"]["preview"]["current_card"]["source_hash"] for v in responses.values()}
        ) == len(responses)


def test_decision_export_replacement_withdrawal_never_revives_signed_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reopen a signed predecessor after its replacement and successor withdrawal."""
    from dataclasses import replace

    from polisyos.core.contracts.decision_validity import (
        DecisionTriggerRecord,
        DecisionTriggerType,
        DecisionValidityEnvelope,
        DecisionValidityEvaluation,
        DecisionValidityStatus,
    )
    from polisyos.scientist.governance.continuous.reports import build_validity_report
    from polisyos.scientist.methods.research_dag.models import (
        ResearchDAGArtifact,
        ResearchDAGNode,
        ResearchNodeType,
    )
    from polisyos.scientist.methods.research_dag.persistence import persist_research_dag
    from polisyos.scientist.publishing import (
        OutputAudience,
        apply_current_decision_grade_export,
        compile_decision_grade_export,
        decision_grade_export_current_card_from_snapshot,
        decision_grade_export_inputs,
        persist_decision_grade_export,
    )
    from tests.unit.runtime.http.test_public_export import (
        _TENANT,
        _build_publication_case,
        _issue_and_read,
        _prepare_and_authorize,
    )
    from tests.unit.scientist.evidence.claims.test_head_index import (
        _build_packet_bound_owner_case,
    )

    case = _build_publication_case(
        tmp_path, monkeypatch, _publication_catalog_source(tmp_path), selected_packet=True
    )
    predecessor_packet = case.packet_ref
    assert predecessor_packet.manifest_profile_sha256 is not None
    with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
        initial_snapshot = case.claim_owner.resolve_current_for_packet(
            decision_packet_ref=predecessor_packet
        )
        evidence_refs = tuple(initial_snapshot.ledger.current_claims[0].evidence_refs)
        assert evidence_refs

    def persist_export(
        owner: Any, packet_ref: ArtifactRef, readback_id: str
    ) -> tuple[ArtifactRef, Any]:
        store = case.context.store
        with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
            current = owner.resolve_current_for_packet(decision_packet_ref=packet_ref)
            head = current.current_head_projection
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
                claim_owner=owner,
                claim_owner_key=head.owner_key,
                continuous_governance_report=build_validity_report(
                    decision_packet_ref=packet_ref, monitor_events=[]
                ),
            )
            saved = persist_decision_grade_export(
                store, export, claim_owner=owner, claim_owner_key=head.owner_key
            )
            ref, envelope = _put_controlled_authority_profile_view(
                store,
                export.model_dump(mode="json"),
                boundary_id="current-decision-card",
                kind=saved.kind,
                schema_name="polisyos.scientist.DecisionGradeExport",
                schema_version="1.1",
                producer=ProducerInfo(component="test.compiler", version="1"),
                tenant_id=_TENANT,
                cell_id=case.cell_id,
                inputs=tuple(decision_grade_export_inputs(export)),
            )
            assert ref.artifact_id == saved.artifact_id
            registry = store.put_json(
                {"fixture": "export-inspection", "edition": readback_id},
                PutOptions(kind="core.registry_bundle", media_type="application/json"),
            )
            run = RunContext.start(
                store=store,
                registry_bundle=registry,
                run_id=readback_id,
                tenant_id=_TENANT,
                cell_id=case.cell_id,
            )
            if packet_ref != predecessor_packet:
                # Authorize the new packet through a real indexed run, as for the predecessor.
                run.add_output(packet_ref)
            run.add_output(ref)
            run.add_output(envelope)
            run.finalize(status="completed")
            case.own_artifacts()
            case.context.run_index.refresh(force=True)
        return ref, export

    def read_card(
        client: Any,
        *,
        stage: str,
        expected_status: str,
        ref: ArtifactRef,
        export: Any,
        owner: Any,
        packet_ref: ArtifactRef,
        headers: dict[str, str],
    ) -> tuple[Any, dict[str, Any]]:
        with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
            projected = export.current_card(
                claim_owner=owner,
                validity=case.decision_validity,
                can_read_packet=lambda target: target
                in {str(packet_ref.artifact_id), str(case.packet_ref.artifact_id)},
            )
            markdown[stage] = projected.render_markdown()
            assert projected.decision_status == expected_status, projected.to_dict()
            assert expected_status in markdown[stage]
        response = client.get(
            f"/api/v1/artifacts/{ref.artifact_id}/content",
            headers=headers,
            params={"manifest_profile_sha256": ref.manifest_profile_sha256},
        )
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        headers["If-None-Match"] = response.headers["etag"]
        body = response.json()
        card = body["artifact"]["preview"]["current_card"]
        assert card["decision_status"] == expected_status, card["decision_warnings"]
        assert card["source_hash"] == projected.source_hash
        assert card["decision_version"] == projected.decision_version
        assert card["decision_can_authorize_action"] is False
        assert card["verdict"] == ("APPROVE" if expected_status == "valid" else "REVIEW")
        responses[stage] = body
        return response, card

    predecessor_ref, predecessor_export = persist_export(
        case.claim_owner, predecessor_packet, "predecessor-readback"
    )
    _prepare_and_authorize(case)
    with case.client() as publisher:
        publication_id, publication = _issue_and_read(case, publisher)
    assert publication["report_authentication"] == "verified"
    assert publication["cryptographic_signature"] == "valid"

    responses: dict[str, dict[str, Any]] = {}
    markdown: dict[str, str] = {}
    headers = {"Authorization": f"Bearer {case.bearer}"}
    with case.client() as client:
        first, first_card = read_card(
            client,
            stage="published",
            expected_status="valid",
            ref=predecessor_ref,
            export=predecessor_export,
            owner=case.claim_owner,
            packet_ref=predecessor_packet,
            headers=headers,
        )
        repeat = client.get(
            f"/api/v1/artifacts/{predecessor_ref.artifact_id}/content",
            headers=headers,
            params={"manifest_profile_sha256": predecessor_ref.manifest_profile_sha256},
        )
        assert repeat.status_code == 200
        assert repeat.headers["etag"] == first.headers["etag"]
        assert repeat.json()["artifact"]["preview"]["current_card"] == first_card

    predecessor_owner = case.claim_owner
    with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
        before = case.decision_validity.read_run_index_projection(predecessor_packet)
        assert before is not None and before.status == DecisionValidityStatus.ACTIVE
        replacement_owner, _, replacement_packet, _ = _build_packet_bound_owner_case(
            store=case.context.store,
            packet_census_store=case.context.store.for_tenant(_TENANT, cell_id=case.cell_id),
            head_index_root=tmp_path / "replacement-heads",
            completed_batches=case.decision_validity,
            claim_metadata={
                "revision": "successor-2",
                "replaced_decision_packet": str(predecessor_packet.artifact_id),
            },
            evidence_refs=evidence_refs,
            selected_packet=True,
        )
        replacement_snapshot = replacement_owner.resolve_current_for_packet(
            decision_packet_ref=replacement_packet
        )
        assert tuple(replacement_snapshot.ledger.current_claims[0].evidence_refs) == evidence_refs
        envelope = DecisionValidityEnvelope(
            decision_lineage_key="synthetic-governed-public-lineage",
            policy_fingerprint="synthetic-governed-public-v1",
        )
        replacement = case.decision_validity.register_decision_packet(
            packet_ref=str(replacement_packet.artifact_id),
            selected_packet_ref=replacement_packet,
            expected_head_packet_ref=predecessor_packet,
            envelope=envelope,
            baseline=DecisionValidityEvaluation(
                decision_lineage_key=envelope.decision_lineage_key,
                status=DecisionValidityStatus.ACTIVE,
            ),
        )
        assert replacement.supersedes_decision_ref == str(predecessor_packet.artifact_id)
        predecessor_projection = case.decision_validity.read_run_index_projection(
            predecessor_packet
        )
        assert predecessor_projection is not None
        assert predecessor_projection.status == DecisionValidityStatus.SUPERSEDED
        assert predecessor_projection.superseded_by_ref == str(replacement_packet.artifact_id)

    replacement_ref, replacement_export = persist_export(
        replacement_owner, replacement_packet, "replacement-readback"
    )
    case.packet_ref = replacement_packet
    case.claim_owner = replacement_owner
    with case.client() as client:
        mismatched_owner = client.get(
            f"/api/v1/artifacts/{predecessor_ref.artifact_id}/download",
            headers={**headers, "Accept": "application/octet-stream"},
            params={"manifest_profile_sha256": predecessor_ref.manifest_profile_sha256},
        )
        assert mismatched_owner.status_code == 403, mismatched_owner.text
        assert mismatched_owner.json()["code"] == "decision_grade_delivery_not_current"
        assert "payload" not in mismatched_owner.json()
        active, active_card = read_card(
            client,
            stage="replacement_active",
            expected_status="valid",
            ref=replacement_ref,
            export=replacement_export,
            owner=case.claim_owner,
            packet_ref=replacement_packet,
            headers=headers,
        )
        repeated_active = client.get(
            f"/api/v1/artifacts/{replacement_ref.artifact_id}/content",
            headers=headers,
            params={"manifest_profile_sha256": replacement_ref.manifest_profile_sha256},
        )
        assert repeated_active.status_code == 200
        assert repeated_active.headers["etag"] == active.headers["etag"]
        assert repeated_active.json()["artifact"]["preview"]["current_card"] == active_card
        with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):
            withdrawn = case.decision_validity.mark_packet_trigger(
                packet_ref=str(replacement_packet.artifact_id),
                trigger=DecisionTriggerRecord(
                    trigger_type=DecisionTriggerType.SOURCE_INVALIDATION,
                    status=DecisionValidityStatus.WITHDRAWN,
                    reason="the retained source was withdrawn after replacement",
                ),
            )
            assert withdrawn.status == DecisionValidityStatus.WITHDRAWN
            historical_status = apply_current_decision_grade_export(
                case.context.store,
                replacement_ref,
                audience=OutputAudience.PUBLIC,
                claim_owner=case.claim_owner,
                claim_owner_key=replacement_snapshot.current_head_projection.owner_key,
                read_limits=decision_grade_read_limits(),
                expected_packet_ref=replacement_packet,
                apply=lambda export, _head, _claims: export.payload["continuous_governance"][
                    "status"
                ],
            )
            assert historical_status == "valid"
        read_card(
            client,
            stage="replacement_withdrawn",
            expected_status="withdrawn",
            ref=replacement_ref,
            export=replacement_export,
            owner=case.claim_owner,
            packet_ref=replacement_packet,
            headers=headers,
        )
        signed_again = client.get(
            "/api/v1/public-decisions/verification",
            params={"record_id": publication_id},
        )
        assert signed_again.status_code == 200, signed_again.text
        assert signed_again.json()["report_authentication"] == "verified"
        assert signed_again.json()["cryptographic_signature"] == "valid"

    current_store = case.context.store
    predecessor_owner = replace(
        predecessor_owner,
        store=current_store,
        root_issuer=replace(predecessor_owner.root_issuer, store=current_store),
        issuance_verifier=replace(predecessor_owner.issuance_verifier, store=current_store),
        decision_packets=replace(predecessor_owner.decision_packets, store=current_store),
        independent_walk=replace(predecessor_owner.independent_walk, store=current_store),
        completed_batches=case.decision_validity,
    )
    case.claim_owner = predecessor_owner
    with case.client() as client:
        prior, prior_card = read_card(
            client,
            stage="predecessor_after_replacement",
            expected_status="superseded",
            ref=predecessor_ref,
            export=predecessor_export,
            owner=case.claim_owner,
            packet_ref=predecessor_packet,
            headers=headers,
        )
        repeated_prior = client.get(
            f"/api/v1/artifacts/{predecessor_ref.artifact_id}/content",
            headers=headers,
            params={"manifest_profile_sha256": predecessor_ref.manifest_profile_sha256},
        )
        assert repeated_prior.status_code == 200
        assert repeated_prior.headers["etag"] == prior.headers["etag"]
        assert repeated_prior.json()["artifact"]["preview"]["current_card"] == prior_card
        with tenant_scope(None, tenant_id=_TENANT, cell_id=case.cell_id):

            def verify_historical(export: Any, head: Any, claim_export: Any) -> bool:
                assert export.payload["continuous_governance"]["status"] == "valid"
                restricted = decision_grade_export_current_card_from_snapshot(
                    export,
                    head=head,
                    claim_export=claim_export,
                    validity=case.decision_validity,
                    selected_packet_ref=predecessor_packet,
                    can_read_packet=lambda target: target == str(predecessor_packet.artifact_id),
                )
                informed = decision_grade_export_current_card_from_snapshot(
                    export,
                    head=head,
                    claim_export=claim_export,
                    validity=case.decision_validity,
                    selected_packet_ref=predecessor_packet,
                    can_read_packet=lambda target: target
                    in {str(predecessor_packet.artifact_id), str(replacement_packet.artifact_id)},
                )
                assert restricted.decision_status == informed.decision_status == "superseded"
                assert restricted.decision_suitability == informed.decision_suitability == "blocked"
                assert restricted.decision_version == informed.decision_version
                replacement_notice = f"replacement={replacement_packet.artifact_id}"
                assert replacement_notice in informed.decision_warnings
                assert replacement_notice not in restricted.decision_warnings
                assert str(replacement_packet.artifact_id) not in restricted.render_markdown()
                assert restricted.source_hash != informed.source_hash
                return True

            verified = apply_current_decision_grade_export(
                case.context.store,
                predecessor_ref,
                audience=OutputAudience.PUBLIC,
                claim_owner=case.claim_owner,
                claim_owner_key=initial_snapshot.current_head_projection.owner_key,
                read_limits=decision_grade_read_limits(),
                expected_packet_ref=predecessor_packet,
                apply=verify_historical,
            )
            assert verified is True


def test_saved_decision_card_preview_preserves_the_exact_owner_label(runtime_api_env) -> None:
    """Do not repair malformed historic verdicts at the HTTP representation boundary."""
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    client = runtime_api_env["client"]
    tenant, cell = runtime_api_env["tenant_a"], runtime_api_env["cell_a"]
    source = AuthorityBoundary(
        authoritative_for=["dashboard_display"],
        may_not_use_for=["execution", "publication"],
        source_authority="deterministic_producer",
        posture="governed",
        rule_version_refs=["test.decision_grade.v1"],
        evidence_kind="measurement",
        decision_grade="decision_admissible",
    )
    grade = source.meet(source).decision_grade
    limited = source.with_partial_evidence_downgrade(
        limitation="incomplete source", may_not_use_for=["execution"]
    ).decision_grade
    assert grade == "decision_admissible" and limited == "advisory_admissible"
    labels = {
        "canonical": grade,
        "limited": limited,
        "padded": f" {grade} ",
        "tab": f"\t{grade}",
        "newline": f"{grade}\n",
        "empty": "",
        "blank": "  ",
        "future": "future_grade",
        "withdrawn": "withdrawn",
    }
    # The manifest binds the permission to display the test object. It does
    # not establish the meaning of a separately stored historical verdict.
    responses = {}
    for name, label in labels.items():
        payload = {
            "run_id": "saved-verdict",
            "verdict": label,
            "confidence": "HIGH",
            "key_metrics": [],
            "issues": {},
        }
        ref, authority = _put_controlled_authority_profile_view(
            ctx.store,
            payload,
            boundary_id=f"saved-decision-{name}",
            kind="scientist.decision_card",
            schema_name="scientist.decision_card",
            producer=ProducerInfo(component="test.saved-decision", version="1"),
            tenant_id=tenant,
            cell_id=cell,
        )
        _record_fixture_owner(
            ctx.store,
            ref,
            authority,
            tenant_id=tenant,
            cell_id=cell,
            runtime_api_env=runtime_api_env,
        )
        result = _runtime_api_request(
            runtime_api_env,
            client.get,
            f"/api/v1/artifacts/{ref.artifact_id}/content",
            params={"manifest_profile_sha256": ref.manifest_profile_sha256},
        )
        assert result.status_code == 200, result.text
        body = result.json()
        artifact = body["artifact"]
        assert artifact["artifact_id"] == str(ref.artifact_id)
        assert artifact["manifest_profile_sha256"] == ref.manifest_profile_sha256
        assert artifact["preview"] == payload
        responses[name] = body
    assert len({body["artifact"]["artifact_id"] for body in responses.values()}) == len(labels)


def test_decision_packet_causal_content_rechecks_linked_report_before_cache(
    runtime_api_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.foundry.methods.causal import AIPWEstimator

    did_report = CausalEffectReport(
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
    )
    treatment = [0.0, 1.0] * 60 + [1.0] * 12
    group = [0.0] * 120 + [1.0] * 12
    aipw_report = AIPWEstimator.pure_step(
        {
            "X": [[value] for value in group],
            "treatment": treatment,
            "outcome": [g + t for g, t in zip(group, treatment, strict=True)],
        },
        {
            "support_strata_columns": [0],
            "n_repeats": 1,
            "crossfit_folds": 3,
            "parallel_folds": False,
            "propensity_backend": "logistic",
            "outcome_backend": "compat_linear",
            "calibration_mode": "none",
            "ci_mode": "wald",
        },
    )["report"]
    assert aipw_report.status is EstimationStatus.ASSUMPTION_FAILED
    assert "missing_observed_treatment_contrast" in aipw_report.status_reason

    for report in (did_report, aipw_report):
        with monkeypatch.context() as revoke_scope:
            _assert_linked_causal_report_rechecks_access(runtime_api_env, revoke_scope, report)


def _assert_linked_causal_report_rechecks_access(
    runtime_api_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, report: CausalEffectReport
) -> None:
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    client = runtime_api_env["client"]
    tenant, cell = runtime_api_env["tenant_a"], runtime_api_env["cell_a"]
    with tenant_scope(None, tenant_id=tenant, cell_id=cell):
        ref = persist_causal_effect_report(
            ensure_ir_artifact_store(ctx.store), report, return_selected_profile=True
        )
    report_ref = ArtifactRef.model_validate(ref.model_dump(mode="json"))
    report_id = str(report_ref.artifact_id)
    edge = input_ref_from_artifact_ref(report_ref, role="artifact.causal_report_ref")

    def packet(point, name):
        return _put_controlled_authority_profile_view(
            ctx.store,
            {
                "artifacts": {"causal_report_ref": report_id},
                "causal": {
                    "report_ref": report_id,
                    "point_estimate": point,
                    "method": report.method.value,
                    "status": report.status.value,
                    "status_reason": report.status_reason,
                    "estimand": report.estimand,
                    "confidence_interval": None,
                    "inference_method": report.inference_method,
                    "diagnostics": [],
                },
            },
            boundary_id=f"night-n11-{report.method.value}-{name}",
            kind="scientist.decision_packet",
            schema_name="scientist.decision_packet",
            producer=ProducerInfo(component="test.night_n11", version="1"),
            tenant_id=tenant,
            cell_id=cell,
            inputs=(edge,),
        )

    selected, selected_authority = packet(None, "selected")
    changed, changed_authority = packet(0, "changed")
    _record_fixture_owner(
        ctx.store,
        report_ref,
        selected,
        selected_authority,
        changed,
        changed_authority,
        tenant_id=tenant,
        cell_id=cell,
        runtime_api_env=runtime_api_env,
    )

    def url(ref: ArtifactRef) -> str:
        return f"/api/v1/artifacts/{ref.artifact_id}/content?manifest_profile_sha256={ref.manifest_profile_sha256}"

    first = _runtime_api_request(runtime_api_env, client.get, url(selected))
    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "no-store"
    actual = first.json()["artifact"]["decision_packet_preview"]
    assert actual["causal_projection_status"] == "reconciled"
    assert actual["causal"]["status"] == report.status.value
    assert actual["causal"]["point_estimate"] is None
    assert actual["causal"]["confidence_interval"] is None
    assert actual["causal"]["status_reason"] == report.status_reason
    assert report_ref.manifest_profile_sha256 != selected.manifest_profile_sha256
    wrong_profile = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"/api/v1/artifacts/{report_id}/content",
        params={"manifest_profile_sha256": selected.manifest_profile_sha256},
    )
    assert wrong_profile.status_code == 404, wrong_profile.text
    assert wrong_profile.json()["code"] == "artifact_manifest_profile_not_found"

    mutated = _runtime_api_request(runtime_api_env, client.get, url(changed))
    assert mutated.status_code == 200, mutated.text
    visible = mutated.json()["artifact"]
    assert visible["preview"]["causal"]["point_estimate"] == 0
    assert visible["decision_packet_preview"]["causal"] is None
    assert visible["decision_packet_preview"]["causal_projection_status"] == "not_established"

    get_owned_artifact_refs = ctx.run_index.get_owned_artifact_refs

    def omit_report_access(
        artifact_id: ArtifactID | str, *, tenant_id: str, cell_id: str | None
    ) -> tuple[ArtifactRef, ...]:
        return tuple(
            candidate
            for candidate in get_owned_artifact_refs(
                artifact_id, tenant_id=tenant_id, cell_id=cell_id
            )
            if candidate != report_ref
        )

    monkeypatch.setattr(ctx.run_index, "get_owned_artifact_refs", omit_report_access)
    stale = _runtime_api_request(
        runtime_api_env,
        client.get,
        url(selected),
        headers={
            "If-None-Match": first.headers["etag"],
            "If-Modified-Since": first.headers["last-modified"],
        },
    )
    assert stale.status_code == 200, stale.text
    assert stale.headers["cache-control"] == "no-store"
    visible = stale.json()["artifact"]
    assert visible["preview"]["causal"]["point_estimate"] is None
    assert visible["decision_packet_preview"]["causal"] is None
    assert visible["decision_packet_preview"]["causal_projection_status"] == "not_established"


def test_eval_safety_projection_is_informational_only(runtime_api_env) -> None:
    runtime_context = runtime_api_env["app"].state.runtime_api_ctx
    store = runtime_context.store
    boundary = AuthorityBoundary(
        boundary_id="eval-safety-artifact-inspector-v1",
        authoritative_for=["runtime_closeout_authority", "dashboard_display"],
        may_not_use_for=[
            "attempted_evaluation_admission",
            "promotion",
            "evaluation_execution",
        ],
        source_authority="deterministic_producer",
        posture="advisory",
        rule_version_refs=["policyos.runtime.eval_safety.metrics_projection.v1"],
        evidence_kind="derivation",
        decision_grade="descriptive_only",
        known_limits=["informational_projection_only"],
    )
    denied_uses = (
        "attempted_evaluation_admission",
        "promotion",
        "evaluation_execution",
    )
    packet = EvalSafetyAuthoritySurfacePacket(
        schema_version="policyos.runtime.eval_safety_surface_packet.v1",
        boundary=boundary,
        surfaces={
            surface: EvalSafetySurfaceDisposition(
                surface=surface,
                purpose=(
                    "dashboard_display" if surface == "dashboard" else "runtime_closeout_authority"
                ),
                status="allow",
                authority_result="informational_projection_only",
                consumed_boundary_id="eval-safety-artifact-inspector-v1",
                projection_scope="faithful_eval_safety_projection",
                may_not_use_for=denied_uses,
            )
            for surface in ("run", "artifact", "lineage", "dashboard")
        },
    )
    projection = EvalSafetyMetricsProjection(
        attempt_disposition="passed",
        selected_decision_artifact_refs=(),
        reconciled_decision_artifact_refs=(),
        unreconciled_decision_artifact_refs=(),
        conflicting_decision_artifact_refs=(),
        denominator_decision_ids=(),
        unsafe_attempt_blocked_count=0,
        near_miss_count=0,
        near_miss_classification_status="complete",
        unclassified_blocked_decision_ids=(),
        reconciliation_status="complete",
        generated_at=datetime(2026, 8, 28, 8, 0, tzinfo=UTC),
        source_event_refs=(),
        authority_boundary=boundary,
        authority_surface_packet=packet,
    )
    identity = evaluation_safety_metrics_projection_identity("artifact")
    ref = store.put_json(
        projection.model_dump(mode="json"),
        PutOptions(
            kind=identity.kind,
            media_type="application/json",
            schema=SchemaInfo(
                name=identity.schema_name,
                version=identity.schema_version,
            ),
        ),
    )
    _record_fixture_owner(
        store,
        ref,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    run_id = "R_eval-safety-artifact-inspector"
    with tenant_scope(
        None,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    ):
        run = RunContext.start(
            store,
            build_default_registry_bundle(store).bundle_ref,
            producer=ProducerInfo(
                component="polisyos.runtime.http.control.evaluation_safety",
                version="1.0.0",
            ),
            run_dir=runtime_context.core_runs_root / run_id,
            run_id=run_id,
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=runtime_api_env["cell_a"],
        )
        run.add_output(ref)
        run.finalize(status="completed")
    runtime_context.run_index.refresh(force=True)

    response = runtime_api_env["client"].get(f"/api/v1/artifacts/{ref.artifact_id}/content")

    assert response.status_code == 200, response.text
    preview = response.json()["artifact"]["preview"]
    assert EvalSafetyMetricsProjection.model_validate(preview) == projection
    denied = _runtime_api_request(
        runtime_api_env,
        authority_surface_decision,
        preview,
        surface="artifact",
        purpose="promotion",
        artifact_store=store,
        artifact_id=ref.artifact_id,
        require_cas_integrity=True,
    )
    assert denied.blocking
    assert "promotion" in projection.authority_boundary.may_not_use_for
    with pytest.raises(ValidationError):
        EvalSafetyCertificate.model_validate(preview)


def test_artifact_manifest_endpoint_returns_canonical_metadata(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    artifact_id = runtime_api_env["workflow_report_artifact_id"]
    response = client.get(f"/api/v1/artifacts/{artifact_id}")
    assert response.status_code == 200

    artifact = response.json()["artifact"]
    assert artifact["artifact_id"] == artifact_id
    assert artifact["kind"] == "scientist.workflow_report"
    assert artifact["schema_name"] == "scientist.workflow_report"


def test_benchmark_accounting_is_exact_and_withholds_inaccessible_sources(
    runtime_api_env,
) -> None:
    """The content endpoint emits verified accounting only for an exact authorized view."""
    ctx = runtime_api_env["app"].state.runtime_api_ctx
    store = ctx.store
    tenant_a, tenant_b = runtime_api_env["tenant_a"], runtime_api_env["tenant_b"]
    cell = runtime_api_env["cell_a"]
    loop_id = "http_scoped_accounting"
    with tenant_scope(None, tenant_id=tenant_a, cell_id=cell):
        suite = BenchmarkSuite(suite_id="http_scoped_accounting")
        suite_ref = persist_benchmark_suite(store, suite, return_selected_profile=True)
        candidate_ref = persist_mutation_artifact(
            store,
            MutationArtifact(loop_id=loop_id, notes=["private prompt: do not expose"]),
            return_selected_profile=True,
        )
        split_ref = persist_split_manifest(
            store,
            BenchmarkSplitManifest(
                suite_id=suite.suite_id,
                hidden_holdout_ids=["private-hidden-case"],
            ),
            suite_ref=suite_ref,
        )
        rule_ref = store.put_json(
            {"rule": "private-rule-r1"},
            PutOptions(
                kind="benchmark.rule",
                media_type="application/json",
                schema=SchemaInfo(name="tests.BenchmarkRule", version="1.0"),
            ),
            return_selected_profile=True,
        )
        event = AgentPipelineCostEvent(
            event_id="private-event-id",
            cost_origin="reported",
            amount=Decimal("0.125"),
            settlement_status="committed",
            durability="ledger",
            control_job_attempt=1,
            receipts=("private-receipt",),
            model="private-provider/model-r1",
        )
        usage_ref = store.put_json(
            {"attempt": 1, "events": [event.model_dump(mode="json")]},
            PutOptions(
                kind="benchmark.usage_report",
                media_type="application/json",
                schema=SchemaInfo(name="tests.BenchmarkUsageReport", version="1.0"),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        evaluation_ref = persist_benchmark_evaluation(
            store,
            BenchmarkEvaluation(
                loop_id=loop_id,
                suite_id=suite.suite_id,
                candidate_ref=candidate_ref,
                runtime_split_type=BenchmarkSplit.HIDDEN_HOLDOUT,
                sample_counts={BenchmarkSplit.HIDDEN_HOLDOUT.value: 1},
                status="limited",
                notes=["private prompt: do not expose"],
                benchmark_suite_ref=suite_ref,
                split_manifest_ref=split_ref,
                benchmark_rule_ref=rule_ref,
                execution_accounting=BenchmarkExecutionAccounting(
                    code_revision="b" * 40,
                    model_revision="private-provider/model-r1",
                    run_mode=BenchmarkSplit.HIDDEN_HOLDOUT,
                    repeat_index=0,
                    expected_attempt_count=1,
                    attempts=(
                        BenchmarkEvaluationAttempt(
                            attempt_index=1,
                            outcome="unsafe_assumption",
                            model_invocations=1,
                            tool_invocations=0,
                            cas_reads=1,
                            cas_writes=0,
                            usage_source_ref=usage_ref,
                            cost_events=(event,),
                            cost_events_complete=True,
                        ),
                    ),
                ),
            ),
        )
    _record_fixture_owner(
        store,
        evaluation_ref,
        suite_ref,
        candidate_ref,
        split_ref,
        rule_ref,
        tenant_id=tenant_a,
        cell_id=cell,
        runtime_api_env=runtime_api_env,
    )
    _record_fixture_owner(
        store,
        usage_ref,
        tenant_id=tenant_b,
        cell_id=cell,
        runtime_api_env=runtime_api_env,
    )

    client = runtime_api_env["client"]
    base_url = f"/api/v1/artifacts/{evaluation_ref.artifact_id}/content"
    unselected = _runtime_api_request(runtime_api_env, client.get, base_url)
    assert unselected.status_code == 409
    assert unselected.json()["code"] == "benchmark_evaluation_exact_profile_required"

    exact_params = {"manifest_profile_sha256": evaluation_ref.manifest_profile_sha256}
    raw_content = _runtime_api_request(
        runtime_api_env,
        client.get,
        base_url,
        params=exact_params,
        headers={"accept": "application/octet-stream"},
    )
    raw_download = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"/api/v1/artifacts/{evaluation_ref.artifact_id}/download",
        params=exact_params,
        headers={"accept": "application/octet-stream"},
    )
    assert raw_content.status_code == 406
    assert raw_content.json()["code"] == "benchmark_evaluation_raw_unsupported"
    assert raw_download.status_code == 406
    assert raw_download.json()["code"] == "benchmark_evaluation_raw_unsupported"

    response = _runtime_api_request(
        runtime_api_env,
        client.get,
        base_url,
        params=exact_params,
    )
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()["artifact"]
    sidecar = body["benchmark_evaluation_accounting"]
    assert body["preview"] is None
    assert sidecar["details_visibility"] == "aggregate_only"
    assert sidecar["expected_attempt_count"] == 1
    assert sidecar["outcome_counts"]["unsafe_assumption"] == 1
    assert sum(sidecar["outcome_counts"].values()) == 1
    assert sidecar["attempts"] == []
    assert sidecar["provider_cost_usd"] is None
    assert sidecar["provider_cost_status"] == "unknown"
    assert sidecar["unpriced_tool_or_cas_use"] is True
    for secret in (
        "private prompt",
        "private-hidden-case",
        "private-rule-r1",
        "private-event-id",
        "private-receipt",
        "private-provider/model-r1",
    ):
        assert secret not in response.text

    with tenant_scope(None, tenant_id=tenant_a, cell_id=cell):
        persisted = read_benchmark_evaluation(store, evaluation_ref)
        accounting = persisted.execution_accounting
        assert accounting is not None and len(accounting.attempts) == 1
        authorized_usage_ref = store.put_json(
            {
                "attempt": 1,
                "authorized_for_tenant": tenant_a,
                "events": [event.model_dump(mode="json")],
            },
            PutOptions(
                kind="benchmark.usage_report",
                media_type="application/json",
                schema=SchemaInfo(name="tests.BenchmarkUsageReport", version="1.0"),
            ),
            canon_spec=CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        authorized_attempt = accounting.attempts[0].model_copy(
            update={"usage_source_ref": authorized_usage_ref}
        )
        authorized_evaluation = persisted.model_copy(
            update={
                "execution_accounting": accounting.model_copy(
                    update={"attempts": (authorized_attempt,)}
                )
            }
        )
        authorized_evaluation_ref = persist_benchmark_evaluation(store, authorized_evaluation)
    _record_fixture_owner(
        store,
        authorized_evaluation_ref,
        authorized_usage_ref,
        suite_ref,
        candidate_ref,
        split_ref,
        rule_ref,
        tenant_id=tenant_a,
        cell_id=cell,
        runtime_api_env=runtime_api_env,
    )
    authorized_params = {
        "manifest_profile_sha256": authorized_evaluation_ref.manifest_profile_sha256
    }
    authorized = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"/api/v1/artifacts/{authorized_evaluation_ref.artifact_id}/content",
        params=authorized_params,
    )
    assert authorized.status_code == 200, authorized.text
    assert authorized.headers["cache-control"] == "no-store"
    authorized_body = authorized.json()["artifact"]
    authorized_sidecar = authorized_body["benchmark_evaluation_accounting"]
    assert authorized_body["preview"] is None
    assert authorized_sidecar["details_visibility"] == "complete"
    assert authorized_sidecar["code_revision"] == "b" * 40
    assert authorized_sidecar["model_revision"] == "private-provider/model-r1"
    assert authorized_sidecar["attempts"][0]["cost_event_ids"] == ["private-event-id"]
    assert authorized_sidecar["attempts"][0]["usage_source_ref"]["artifact_id"] == str(
        authorized_usage_ref.artifact_id
    )
    assert Decimal(str(authorized_sidecar["provider_cost_usd"])) == Decimal("0.125")
    assert "private prompt" not in authorized.text
    assert "private-hidden-case" not in authorized.text


def test_artifact_content_preview_enforces_max_bytes(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    artifact_id = runtime_api_env["binary_artifact_id"]
    response = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"/api/v1/artifacts/{artifact_id}/content?max_bytes=1024",
    )
    assert response.status_code == 200

    preview = response.json()["artifact"]
    assert preview["artifact_id"] == artifact_id
    assert preview["truncated"] is True
    assert preview["max_bytes"] == 1024
    content_with_larger_limit = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"/api/v1/artifacts/{artifact_id}/content",
        params={"max_bytes": 2048},
    )
    raw_content = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"/api/v1/artifacts/{artifact_id}/content",
        headers={"Accept": "application/octet-stream"},
    )
    assert content_with_larger_limit.status_code == 200, content_with_larger_limit.text
    assert raw_content.status_code == 200, raw_content.text
    assert content_with_larger_limit.headers["etag"] != response.headers["etag"]
    assert raw_content.headers["etag"] not in {
        response.headers["etag"],
        content_with_larger_limit.headers["etag"],
    }

    secret = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"/api/v1/artifacts/{runtime_api_env['secret_artifact_id']}/content",
    )
    assert secret.status_code == 409
    secret_decision = secret.json()["extensions"]["authority_surface_decision"]
    assert secret.json()["code"] == "authority_surface_admission_blocked"
    assert secret_decision["reason"] == "secret_pii_surface_blocked"
    assert any(
        contributor["basis"] == "selected_manifest"
        and contributor["authority_boundary_ref"] == "boundary-runtime-api-secret-lineage-refusal"
        and contributor["reason"] == "authority_purpose_forbidden"
        and contributor["visible_downgrade"]
        for contributor in secret_decision["authority_contributors"]
    )


def test_current_inspector_emits_computed_status_for_content_and_schema(
    runtime_api_env,
) -> None:
    client = runtime_api_env["client"]
    artifact_id = runtime_api_env["binary_artifact_id"]

    content = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"/api/v1/artifacts/{artifact_id}/content",
    )
    schema = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"/api/v1/artifacts/{artifact_id}/schema",
    )

    assert content.status_code == 200, content.text
    assert schema.status_code == 200, schema.text
    assert content.json()["artifact"]["canon_read_status"] == "not_applicable"
    assert schema.json()["schema"]["canon_read_status"] == "not_applicable"


def test_artifact_lineage_and_schema_endpoints(runtime_api_env) -> None:
    client = runtime_api_env["client"]
    artifact_id = runtime_api_env["workflow_report_artifact_id"]

    lineage = client.get(f"/api/v1/artifacts/{artifact_id}/lineage")
    assert lineage.status_code == 200
    lineage_payload = lineage.json()["lineage"]
    assert lineage_payload["total_nodes"] >= 1
    assert artifact_id in lineage_payload["root_artifact_ids"]

    schema = client.get(f"/api/v1/artifacts/{artifact_id}/schema")
    assert schema.status_code == 200
    schema_payload = schema.json()["schema"]
    assert schema_payload["schema_name"] == "scientist.workflow_report"


def test_artifact_inspector_resolves_exact_manifest_profile_for_all_views(
    runtime_api_env,
) -> None:
    client = runtime_api_env["client"]
    runtime_context = runtime_api_env["app"].state.runtime_api_ctx
    store = runtime_context.store
    payload = {"same_blob": True}
    producer = ProducerInfo(component="test.profile_inspector", version="1")
    first, first_envelope = _put_controlled_authority_profile_view(
        store,
        payload,
        boundary_id="boundary-profile-inspector-first",
        kind="test.profile_inspector.first",
        schema_name="test.profile_inspector.first",
        producer=producer,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    second, second_envelope = _put_controlled_authority_profile_view(
        store,
        payload,
        boundary_id="boundary-profile-inspector-second",
        kind="test.profile_inspector.second",
        schema_name="test.profile_inspector.second",
        producer=producer,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    assert first.artifact_id == second.artifact_id
    assert first.manifest_profile_sha256 is not None
    assert second.manifest_profile_sha256 is not None
    assert first.manifest_profile_sha256 != second.manifest_profile_sha256
    _record_fixture_owner(
        store,
        first_envelope,
        second_envelope,
        first,
        second,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
        runtime_api_env=runtime_api_env,
    )

    def selected_url(suffix: str, profile: str) -> str:
        path = f"/api/v1/artifacts/{first.artifact_id}"
        if suffix:
            path = f"{path}/{suffix}"
        return f"{path}?manifest_profile_sha256={profile}"

    first_manifest = _runtime_api_request(
        runtime_api_env, client.get, selected_url("", first.manifest_profile_sha256)
    )
    second_manifest = _runtime_api_request(
        runtime_api_env, client.get, selected_url("", second.manifest_profile_sha256)
    )
    first_preview = _runtime_api_request(
        runtime_api_env,
        client.get,
        selected_url("content", first.manifest_profile_sha256),
    )
    second_preview = _runtime_api_request(
        runtime_api_env,
        client.get,
        selected_url("content", second.manifest_profile_sha256),
    )
    first_schema = _runtime_api_request(
        runtime_api_env,
        client.get,
        selected_url("schema", first.manifest_profile_sha256),
    )
    second_schema = _runtime_api_request(
        runtime_api_env,
        client.get,
        selected_url("schema", second.manifest_profile_sha256),
    )
    first_lineage = _runtime_api_request(
        runtime_api_env,
        client.get,
        selected_url("lineage", first.manifest_profile_sha256),
    )
    second_lineage = _runtime_api_request(
        runtime_api_env,
        client.get,
        selected_url("lineage", second.manifest_profile_sha256),
    )
    first_download = _runtime_api_request(
        runtime_api_env,
        client.get,
        selected_url("download", first.manifest_profile_sha256),
    )
    second_download = _runtime_api_request(
        runtime_api_env,
        client.get,
        selected_url("download", second.manifest_profile_sha256),
    )

    assert first_manifest.status_code == second_manifest.status_code == 200
    assert first_manifest.json()["artifact"]["manifest_profile_sha256"] == (
        first.manifest_profile_sha256
    )
    assert first_manifest.json()["artifact"]["kind"] == "test.profile_inspector.first"
    assert second_manifest.json()["artifact"]["manifest_profile_sha256"] == (
        second.manifest_profile_sha256
    )
    assert second_manifest.json()["artifact"]["kind"] == "test.profile_inspector.second"
    assert first_preview.status_code == second_preview.status_code == 200
    assert first_preview.json()["artifact"]["manifest_profile_sha256"] == (
        first.manifest_profile_sha256
    )
    assert second_preview.json()["artifact"]["manifest_profile_sha256"] == (
        second.manifest_profile_sha256
    )
    assert first_preview.json()["artifact"]["preview"] == payload
    assert second_preview.json()["artifact"]["preview"] == payload
    assert first_schema.json()["schema"]["schema_name"] == ("test.profile_inspector.first")
    assert second_schema.json()["schema"]["schema_name"] == ("test.profile_inspector.second")
    assert first_lineage.status_code == second_lineage.status_code == 200
    assert (
        first_lineage.json()["lineage"]["root_artifact_refs"][0]["manifest_profile_sha256"]
        == first.manifest_profile_sha256
    )
    assert (
        second_lineage.json()["lineage"]["root_artifact_refs"][0]["manifest_profile_sha256"]
        == second.manifest_profile_sha256
    )
    assert (
        first_lineage.json()["lineage"]["nodes"][0]["manifest_profile_sha256"]
        == first.manifest_profile_sha256
    )
    assert (
        second_lineage.json()["lineage"]["nodes"][0]["manifest_profile_sha256"]
        == second.manifest_profile_sha256
    )
    assert first_download.status_code == second_download.status_code == 200
    assert first_download.content == second_download.content
    assert first_download.headers["content-type"] == second_download.headers["content-type"]
    assert first_download.headers["etag"] != second_download.headers["etag"]

    default_profile = artifact_manifest_profile_sha256(
        _runtime_api_request(runtime_api_env, store.get_manifest, first.artifact_id)
    )

    def profile_for_relation(response, relation: str) -> str:
        links = response.headers["link"].split(", ")
        selected = next(
            link for link in links if link.rsplit("; rel=", 1)[1].strip('"') == relation
        )
        href = selected.rsplit("; rel=", 1)[0].strip("<>")
        return parse_qs(urlsplit(href).query)["manifest_profile_sha256"][0]

    profile_relations = ("self", "preview", "download", "describedby", "related")
    for relation in profile_relations:
        assert profile_for_relation(first_download, relation) == first.manifest_profile_sha256
        assert profile_for_relation(second_download, relation) == second.manifest_profile_sha256

    default_views = {}
    for suffix in ("", "content", "schema", "lineage", "download"):
        path = f"/api/v1/artifacts/{first.artifact_id}"
        if suffix:
            path = f"{path}/{suffix}"
        view = _runtime_api_request(runtime_api_env, client.get, path)
        assert view.status_code == 200
        default_views[suffix] = (path, view)
        for relation in profile_relations:
            assert profile_for_relation(view, relation) == default_profile

    default_lineage = default_views["lineage"][1]
    default_root_ref = default_lineage.json()["lineage"]["root_artifact_refs"][0]
    assert default_root_ref["manifest_profile_sha256"] == default_profile

    for path, view in default_views.values():
        not_modified = _runtime_api_request(
            runtime_api_env,
            client.get,
            path,
            headers={"If-None-Match": view.headers["etag"]},
        )
        assert not_modified.status_code == 304
        for relation in profile_relations:
            assert profile_for_relation(not_modified, relation) == default_profile

    for suffix, first_view, second_view in (
        ("", first_manifest, second_manifest),
        ("content", first_preview, second_preview),
        ("schema", first_schema, second_schema),
        ("lineage", first_lineage, second_lineage),
        ("download", first_download, second_download),
    ):
        assert first_view.headers["etag"] != second_view.headers["etag"]
        path = f"/api/v1/artifacts/{first.artifact_id}"
        if suffix:
            path = f"{path}/{suffix}"
        other_profile_with_first_etag = _runtime_api_request(
            runtime_api_env,
            client.get,
            path,
            params={"manifest_profile_sha256": second.manifest_profile_sha256},
            headers={"If-None-Match": first_view.headers["etag"]},
        )
        assert other_profile_with_first_etag.status_code == 200
        assert other_profile_with_first_etag.headers["etag"] == (second_view.headers["etag"])

    for suffix in ("content", "download"):
        missing_profile = _runtime_api_request(
            runtime_api_env, client.get, selected_url(suffix, "sha256:" + "f" * 64)
        )
        malformed_profile = _runtime_api_request(
            runtime_api_env, client.get, selected_url(suffix, "invalid")
        )
        assert missing_profile.status_code == 404
        assert missing_profile.json()["code"] == "artifact_manifest_profile_not_found"
        assert malformed_profile.status_code == 422

    for suffix in ("", "content", "schema", "lineage", "download"):
        path = f"/api/v1/artifacts/{first.artifact_id}"
        if suffix:
            path = f"{path}/{suffix}"
        for repeated_profiles in (
            (first.manifest_profile_sha256, second.manifest_profile_sha256),
            (first.manifest_profile_sha256, first.manifest_profile_sha256),
        ):
            response = _runtime_api_request(
                runtime_api_env,
                client.get,
                path,
                params=[
                    ("manifest_profile_sha256", repeated_profiles[0]),
                    ("manifest_profile_sha256", repeated_profiles[1]),
                ],
            )
            assert response.status_code == 400
            assert response.json()["code"] == "ambiguous_manifest_profile_selector"

    with tenant_scope(
        None,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    ):
        unbound_first = profile_bound_ref(
            store,
            store.put_json(
                payload,
                PutOptions(
                    kind="test.profile_inspector.unbound.first",
                    media_type="application/json",
                    producer=producer,
                    schema=SchemaInfo(name="test.profile_inspector.unbound.first", version="1"),
                ),
            ),
        )
        unbound_second = profile_bound_ref(
            store,
            store.put_json(
                payload,
                PutOptions(
                    kind="test.profile_inspector.unbound.second",
                    media_type="application/json",
                    producer=producer,
                    schema=SchemaInfo(name="test.profile_inspector.unbound.second", version="1"),
                ),
            ),
        )
    assert unbound_first.artifact_id == unbound_second.artifact_id == first.artifact_id
    assert unbound_first.manifest_profile_sha256 != unbound_second.manifest_profile_sha256
    _record_fixture_owner(
        store,
        unbound_first,
        unbound_second,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
        runtime_api_env=runtime_api_env,
    )
    for ref in (unbound_first, unbound_second):
        for suffix in ("", "content", "schema", "lineage", "download"):
            path = f"/api/v1/artifacts/{ref.artifact_id}"
            if suffix:
                path = f"{path}/{suffix}"
            refusal = _runtime_api_request(
                runtime_api_env,
                client.get,
                path,
                params={"manifest_profile_sha256": ref.manifest_profile_sha256},
            )
            assert refusal.status_code == 409
            assert refusal.json()["code"] == "authority_surface_admission_blocked"
            assert (
                refusal.json()["extensions"]["authority_surface_decision"]["reason"]
                == "authority_surface_signal_missing"
            )

    for ref, expected_boundary_id in (
        (first, "boundary-profile-inspector-first"),
        (second, "boundary-profile-inspector-second"),
    ):
        scope_control = _runtime_api_request(
            runtime_api_env,
            authority_surface_decision,
            None,
            surface="artifact",
            purpose="claim_authority",
            artifact_store=store,
            artifact_ref=ref,
        )
        selected_contributor = next(
            row for row in scope_control.authority_contributors if row.basis == "selected_manifest"
        )
        assert selected_contributor.authority_boundary_ref == expected_boundary_id
        assert selected_contributor.status == "downgraded"
        assert selected_contributor.reason == "authority_purpose_forbidden"


def test_selected_manifest_lineage_preserves_each_input_profile(
    runtime_api_env,
) -> None:
    client = runtime_api_env["client"]
    store = runtime_api_env["app"].state.runtime_api_ctx.store
    producer = ProducerInfo(component="test.profile_lineage", version="1")

    # Keep the original unlinked parent/child profile siblings as a refusal
    # control: selector identity alone cannot authorize lineage disclosure.
    with tenant_scope(
        None,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    ):
        parent_first = store.put_json(
            {"parent": "same bytes"},
            PutOptions(
                kind="test.profile_lineage.parent.first",
                media_type="application/json",
                producer=producer,
                schema=SchemaInfo(name="test.profile_lineage.parent.first", version="1"),
            ),
        )
        parent_first = profile_bound_ref(store, parent_first)
        parent_second = store.put_json(
            {"parent": "same bytes"},
            PutOptions(
                kind="test.profile_lineage.parent.second",
                media_type="application/json",
                producer=producer,
                schema=SchemaInfo(name="test.profile_lineage.parent.second", version="1"),
            ),
        )
        parent_second = profile_bound_ref(store, parent_second)
    assert parent_first.artifact_id == parent_second.artifact_id
    assert parent_first.manifest_profile_sha256 != parent_second.manifest_profile_sha256
    _record_fixture_owner(
        store,
        parent_first,
        parent_second,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
        runtime_api_env=runtime_api_env,
    )

    with tenant_scope(
        None,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    ):
        child_first = store.put_json(
            {"child": "same bytes"},
            PutOptions(
                kind="test.profile_lineage.child",
                media_type="application/json",
                producer=producer,
                inputs=[
                    InputRef(
                        artifact_id=parent_first.artifact_id,
                        manifest_profile_sha256=parent_first.manifest_profile_sha256,
                        role="source",
                    )
                ],
            ),
        )
        child_first = profile_bound_ref(store, child_first)
        child_second = store.put_json(
            {"child": "same bytes"},
            PutOptions(
                kind="test.profile_lineage.child",
                media_type="application/json",
                producer=producer,
                inputs=[
                    InputRef(
                        artifact_id=parent_second.artifact_id,
                        manifest_profile_sha256=parent_second.manifest_profile_sha256,
                        role="source",
                    )
                ],
            ),
        )
        child_second = profile_bound_ref(store, child_second)
    assert child_first.artifact_id == child_second.artifact_id
    assert child_first.manifest_profile_sha256 != child_second.manifest_profile_sha256
    _record_fixture_owner(
        store,
        child_first,
        child_second,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
        runtime_api_env=runtime_api_env,
    )

    for ref in (child_first, child_second):
        refusal = _runtime_api_request(
            runtime_api_env,
            client.get,
            f"/api/v1/artifacts/{ref.artifact_id}/lineage",
            params={"manifest_profile_sha256": ref.manifest_profile_sha256},
        )
        assert refusal.status_code == 409
        assert refusal.json()["code"] == "authority_surface_admission_blocked"
        assert (
            refusal.json()["extensions"]["authority_surface_decision"]["reason"]
            == "authority_surface_signal_missing"
        )

    controlled_parent_first, parent_envelope_first = _put_controlled_authority_profile_view(
        store,
        {"parent": "same bytes"},
        boundary_id="boundary-profile-lineage-parent-first",
        kind="test.profile_lineage.controlled_parent.first",
        schema_name="test.profile_lineage.controlled_parent.first",
        producer=producer,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    controlled_parent_second, parent_envelope_second = _put_controlled_authority_profile_view(
        store,
        {"parent": "same bytes"},
        boundary_id="boundary-profile-lineage-parent-second",
        kind="test.profile_lineage.controlled_parent.second",
        schema_name="test.profile_lineage.controlled_parent.second",
        producer=producer,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    )
    assert controlled_parent_first.artifact_id == controlled_parent_second.artifact_id
    assert (
        controlled_parent_first.manifest_profile_sha256
        != controlled_parent_second.manifest_profile_sha256
    )
    _record_fixture_owner(
        store,
        parent_envelope_first,
        parent_envelope_second,
        controlled_parent_first,
        controlled_parent_second,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
        runtime_api_env=runtime_api_env,
    )

    controlled_parent_first_source = InputRef(
        artifact_id=controlled_parent_first.artifact_id,
        manifest_profile_sha256=controlled_parent_first.manifest_profile_sha256,
        role="source",
    )
    controlled_parent_second_source = InputRef(
        artifact_id=controlled_parent_second.artifact_id,
        manifest_profile_sha256=controlled_parent_second.manifest_profile_sha256,
        role="source",
    )
    with tenant_scope(
        None,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
    ):
        controlled_child_first, child_envelope_first = _put_controlled_authority_profile_view(
            store,
            {"child": "same bytes"},
            boundary_id="boundary-profile-lineage-child-first",
            kind="test.profile_lineage.controlled_child",
            schema_name="test.profile_lineage.controlled_child",
            producer=producer,
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=runtime_api_env["cell_a"],
            inputs=(controlled_parent_first_source,),
        )
        controlled_child_second, child_envelope_second = _put_controlled_authority_profile_view(
            store,
            {"child": "same bytes"},
            boundary_id="boundary-profile-lineage-child-second",
            kind="test.profile_lineage.controlled_child",
            schema_name="test.profile_lineage.controlled_child",
            producer=producer,
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=runtime_api_env["cell_a"],
            inputs=(controlled_parent_second_source,),
        )
    assert controlled_child_first.artifact_id == controlled_child_second.artifact_id
    assert (
        controlled_child_first.manifest_profile_sha256
        != controlled_child_second.manifest_profile_sha256
    )
    _record_fixture_owner(
        store,
        child_envelope_first,
        child_envelope_second,
        controlled_child_first,
        controlled_child_second,
        tenant_id=runtime_api_env["tenant_a"],
        cell_id=runtime_api_env["cell_a"],
        runtime_api_env=runtime_api_env,
    )

    def source_input_identity(input_ref: InputRef) -> tuple[str, str | None, str]:
        return (
            str(input_ref.artifact_id),
            input_ref.manifest_profile_sha256,
            input_ref.role,
        )

    def persisted_source_inputs(
        produced_ref: ArtifactRef,
        declared_inputs: tuple[InputRef, ...],
    ) -> tuple[InputRef, ...]:
        verification = _runtime_api_request(runtime_api_env, store.verify, produced_ref)
        assert verification.ok
        manifest = _runtime_api_request(runtime_api_env, store.get_manifest, produced_ref)
        persisted_inputs = tuple(
            input_ref for input_ref in manifest.inputs if input_ref.role == "source"
        )
        assert Counter(map(source_input_identity, persisted_inputs)) == Counter(
            map(source_input_identity, declared_inputs)
        )
        return persisted_inputs

    first_source_inputs = persisted_source_inputs(
        controlled_child_first, (controlled_parent_first_source,)
    )
    second_source_inputs = persisted_source_inputs(
        controlled_child_second, (controlled_parent_second_source,)
    )

    def assert_source_edges_match_persisted_inputs(
        view: dict[str, object],
        produced_ref: ArtifactRef,
        source_inputs: tuple[InputRef, ...],
    ) -> None:
        edges = view["edges"]
        assert isinstance(edges, list)
        actual_source_edges = []
        for edge in edges:
            assert isinstance(edge, dict)
            if (
                edge.get("parent_artifact_id") == str(produced_ref.artifact_id)
                and edge.get("role") == "source"
            ):
                actual_source_edges.append(
                    (
                        edge["parent_artifact_id"],
                        edge["parent_manifest_profile_sha256"],
                        edge["child_artifact_id"],
                        edge["child_manifest_profile_sha256"],
                        edge["role"],
                    )
                )
        expected_source_edges = [
            (
                str(produced_ref.artifact_id),
                produced_ref.manifest_profile_sha256,
                str(input_ref.artifact_id),
                input_ref.manifest_profile_sha256,
                input_ref.role,
            )
            for input_ref in source_inputs
        ]
        assert Counter(actual_source_edges) == Counter(expected_source_edges), (
            "lineage source edges differ from the byte-verified producer inputs"
        )

    def lineage(ref: ArtifactRef) -> dict[str, object]:
        response = _runtime_api_request(
            runtime_api_env,
            client.get,
            f"/api/v1/artifacts/{ref.artifact_id}/lineage",
            params={"manifest_profile_sha256": ref.manifest_profile_sha256},
        )
        assert response.status_code == 200, response.text
        return response.json()["lineage"]

    first_view = lineage(controlled_child_first)
    second_view = lineage(controlled_child_second)

    def parent_profile(view: dict[str, object]) -> str | None:
        nodes = view["nodes"]
        assert isinstance(nodes, list)
        parent_nodes = [
            node
            for node in nodes
            if node["artifact_id"] == str(controlled_parent_first.artifact_id)
        ]
        assert len(parent_nodes) == 1
        return parent_nodes[0]["manifest_profile_sha256"]

    assert parent_profile(first_view) == controlled_parent_first.manifest_profile_sha256
    assert parent_profile(second_view) == controlled_parent_second.manifest_profile_sha256
    assert parent_profile(first_view) != parent_profile(second_view)
    assert_source_edges_match_persisted_inputs(
        first_view, controlled_child_first, first_source_inputs
    )
    assert_source_edges_match_persisted_inputs(
        second_view, controlled_child_second, second_source_inputs
    )

    first_edges = first_view["edges"]
    assert isinstance(first_edges, list)
    assert len(first_source_inputs) == 1
    source_input = first_source_inputs[0]
    valid_source_edge = {
        "parent_artifact_id": str(controlled_child_first.artifact_id),
        "parent_manifest_profile_sha256": controlled_child_first.manifest_profile_sha256,
        "child_artifact_id": str(source_input.artifact_id),
        "child_manifest_profile_sha256": source_input.manifest_profile_sha256,
        "role": "source",
    }
    assert valid_source_edge in first_edges
    wrong_dependency_profile = "sha256:" + "f" * 64
    assert wrong_dependency_profile != source_input.manifest_profile_sha256
    wrong_profile_source_edge = {
        **valid_source_edge,
        "child_manifest_profile_sha256": wrong_dependency_profile,
    }
    divergent_view = {
        **first_view,
        "edges": [*first_edges, wrong_profile_source_edge],
    }
    with pytest.raises(AssertionError, match="lineage source edges differ"):
        assert_source_edges_match_persisted_inputs(
            divergent_view, controlled_child_first, first_source_inputs
        )

    scope_control = _runtime_api_request(
        runtime_api_env,
        authority_surface_decision,
        None,
        surface="lineage",
        purpose="claim_authority",
        artifact_store=store,
        artifact_ref=controlled_child_first,
    )
    selected_contributor = next(
        row for row in scope_control.authority_contributors if row.basis == "selected_manifest"
    )
    assert selected_contributor.status == "downgraded"
    assert selected_contributor.reason == "authority_purpose_forbidden"


def test_unqualified_manifest_view_revalidates_cache_and_304_keeps_resolved_link(
    runtime_api_env,
) -> None:
    client = runtime_api_env["client"]
    artifact_id = runtime_api_env["workflow_report_artifact_id"]
    path = f"/api/v1/artifacts/{artifact_id}"

    default_view = _runtime_api_request(runtime_api_env, client.get, path)
    assert default_view.status_code == 200
    assert default_view.headers["cache-control"] == "private, no-cache"
    resolved_profile = default_view.json()["artifact"]["manifest_profile_sha256"]
    assert resolved_profile.startswith("sha256:")

    default_not_modified = _runtime_api_request(
        runtime_api_env,
        client.get,
        path,
        headers={"If-None-Match": default_view.headers["etag"]},
    )
    assert default_not_modified.status_code == 304
    assert default_not_modified.headers["cache-control"] == "private, no-cache"
    link = default_not_modified.headers["link"].split(", ", 1)[0]
    href = link.split(";", 1)[0].strip("<>")
    assert parse_qs(urlsplit(href).query)["manifest_profile_sha256"] == [resolved_profile]

    selected = _runtime_api_request(
        runtime_api_env,
        client.get,
        path,
        params={"manifest_profile_sha256": resolved_profile},
    )
    assert selected.status_code == 200
    assert selected.headers["cache-control"] == "private, max-age=31536000, immutable"


def test_selected_manifest_authority_controls_all_artifact_http_surfaces(
    runtime_api_env,
) -> None:
    runtime_context = runtime_api_env["app"].state.runtime_api_ctx
    store = runtime_context.store
    client = runtime_api_env["client"]
    permitted_purposes = [
        "runtime_closeout_authority",
        "dashboard_display",
        "publication",
    ]
    denied_purposes = list(permitted_purposes)

    def envelope_ref(
        label: str,
        *,
        denied: bool,
        denied_purpose: str | None = None,
        kind: str = "runtime_quality.evidence_authority_envelope",
    ) -> ArtifactRef:
        may_not_use_for = (
            ([denied_purpose] if denied_purpose is not None else denied_purposes)
            if denied
            else ["evaluation_execution"]
        )
        payload = {
            "authority_result": "authority",
            "legacy_path_disposition": "authority_path",
            "authority_boundary": {
                "boundary_id": f"boundary://{label}",
                "source_authority": "runtime_quality",
                "posture": "authority",
                "authoritative_for": permitted_purposes,
                "may_not_use_for": may_not_use_for,
                "rule_version_refs": ["rule://s3-profile-surface-test"],
            },
        }
        return store.put_json(
            payload,
            PutOptions(
                kind=kind,
                media_type="application/json",
                schema=SchemaInfo(
                    name="runtime_quality.evidence_authority_envelope",
                    version="1.0.0",
                ),
                producer=ProducerInfo(
                    component="polisyos.tests.s3-profile-authority",
                    version=label,
                ),
            ),
            return_selected_profile=True,
        )

    def authority_link(ref: ArtifactRef) -> ArtifactAuthorityInfo:
        return ArtifactAuthorityInfo(
            authority_envelope_ref=str(ref.artifact_id),
            authority_envelope_manifest_profile_sha256=ref.manifest_profile_sha256,
            diagnostic_event_ref="sha256:" + "2" * 64,
            manifest_ref=f"cas-manifest://{ref.artifact_id}",
            payload_sha256=ref.artifact_id.hex,
        )

    def persist_view_pair(
        label: str,
        *,
        payload_label: str | None = None,
        default_denied: bool,
        selected_denied: bool,
        inline_denied: bool | None = None,
        selected_denied_purpose: str | None = None,
        selected_envelope_kind: str = "runtime_quality.evidence_authority_envelope",
        selected_authority_link: ArtifactAuthorityInfo | None = None,
    ) -> tuple[ArtifactRef, ArtifactRef]:
        payload: dict[str, object] = {
            "run_id": f"R_s3_profile_{payload_label or label}",
            "governance": {},
            "diagnostics_summary": {},
        }
        if inline_denied is not None:
            payload.update(
                {
                    "authority_result": "authority",
                    "legacy_path_disposition": "authority_path",
                    "authority_boundary": {
                        "boundary_id": f"boundary://inline-{label}",
                        "source_authority": "runtime_quality",
                        "posture": "authority",
                        "authoritative_for": permitted_purposes,
                        "may_not_use_for": (
                            denied_purposes if inline_denied else ["evaluation_execution"]
                        ),
                        "rule_version_refs": ["rule://s3-profile-authority-inline-test"],
                    },
                }
            )

        def write_options(
            ref: ArtifactRef,
            authority_override: ArtifactAuthorityInfo | None = None,
        ) -> PutOptions:
            return PutOptions(
                kind="runtime.test_payload",
                media_type="application/json",
                schema=SchemaInfo(name="runtime.test_payload", version="1.0.0"),
                authority=authority_override or authority_link(ref),
            )

        # Write under the real fixture owner, including when this payload ID
        # already belongs to an earlier selected view in the same test.
        with tenant_scope(
            None, tenant_id=runtime_api_env["tenant_a"], cell_id=runtime_api_env["cell_a"]
        ):
            default_envelope = envelope_ref(f"{label}-default", denied=default_denied)
            selected_envelope = envelope_ref(
                f"{label}-selected",
                denied=selected_denied,
                denied_purpose=selected_denied_purpose,
                kind=selected_envelope_kind,
            )
            default_ref = store.put_json(
                payload,
                write_options(default_envelope),
                return_selected_profile=True,
            )
            selected_ref = store.put_json(
                payload,
                write_options(selected_envelope, selected_authority_link),
                return_selected_profile=True,
            )
        assert default_ref.artifact_id == selected_ref.artifact_id
        assert selected_ref.manifest_profile_sha256 is not None
        _record_fixture_owner(
            store,
            default_envelope,
            selected_envelope,
            default_ref,
            selected_ref,
            tenant_id=runtime_api_env["tenant_a"],
            cell_id=runtime_api_env["cell_a"],
            runtime_api_env=runtime_api_env,
        )
        return default_ref, selected_ref

    def request_surfaces(
        ref: ArtifactRef,
        *,
        selected: bool,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        artifact_id = str(ref.artifact_id)
        query = {"manifest_profile_sha256": ref.manifest_profile_sha256} if selected else {}
        render_body: dict[str, object] = {
            "genre": "expert_vysnovok",
            "jurisdiction": "ua",
            "language": "uk",
        }
        if selected:
            render_body["manifest_profile_sha256"] = ref.manifest_profile_sha256
        export_query: dict[str, object] = {
            "format": "html",
            "genre": "expert_vysnovok",
            "jurisdiction": "ua",
            "language": "uk",
        }
        export_query.update(query)
        base = f"/api/v1/artifacts/{artifact_id}"
        return {
            "manifest": _runtime_api_request(
                runtime_api_env, client.get, base, params=query, headers=headers
            ),
            "content": _runtime_api_request(
                runtime_api_env,
                client.get,
                f"{base}/content",
                params=query,
                headers=headers,
            ),
            "content_raw": _runtime_api_request(
                runtime_api_env,
                client.get,
                f"{base}/content",
                params=query,
                headers={"accept": "application/octet-stream", **(headers or {})},
            ),
            "lineage": _runtime_api_request(
                runtime_api_env,
                client.get,
                f"{base}/lineage",
                params=query,
                headers=headers,
            ),
            "schema": _runtime_api_request(
                runtime_api_env,
                client.get,
                f"{base}/schema",
                params=query,
                headers=headers,
            ),
            "download": _runtime_api_request(
                runtime_api_env,
                client.get,
                f"{base}/download",
                params=query,
                headers={"accept": "application/octet-stream", **(headers or {})},
            ),
            "render": _runtime_api_request(
                runtime_api_env,
                client.post,
                f"{base}/render",
                json=render_body,
                headers=headers,
            ),
            "export": _runtime_api_request(
                runtime_api_env,
                client.get,
                f"{base}/export",
                params=export_query,
                headers=headers,
            ),
        }

    cases = (
        (
            persist_view_pair("default-allows", default_denied=False, selected_denied=True),
            True,
            False,
        ),
        (
            persist_view_pair("selected-allows", default_denied=True, selected_denied=False),
            False,
            True,
        ),
    )
    for (default_ref, selected_ref), default_allowed, selected_allowed in cases:
        for ref, selected, allowed in (
            (default_ref, False, default_allowed),
            (selected_ref, True, selected_allowed),
        ):
            expected = 200 if allowed else 409
            for surface, response in request_surfaces(ref, selected=selected).items():
                assert response.status_code == expected, (
                    surface,
                    selected,
                    response.status_code,
                    response.text,
                )
                if not allowed:
                    assert response.json()["code"] == "authority_surface_admission_blocked"

    route_gate_purposes = {
        # Values are the complete effective-purpose set from the ordered route
        # and service checks. `content_raw` is the raw representation branch of
        # GET /content; the JSON preview has an additional dashboard check.
        "manifest": ("runtime_closeout_authority", "dashboard_display"),
        "content": ("runtime_closeout_authority", "dashboard_display"),
        "content_raw": ("runtime_closeout_authority",),
        "lineage": ("runtime_closeout_authority",),
        "schema": ("runtime_closeout_authority", "dashboard_display"),
        "download": ("runtime_closeout_authority",),
        "render": ("dashboard_display",),
        "export": ("publication",),
    }
    denied_routes_by_purpose = {
        purpose: {
            route_name
            for route_name, gate_purposes in route_gate_purposes.items()
            if purpose in gate_purposes
        }
        for purpose in permitted_purposes
    }
    for denied_purpose, denied_routes in denied_routes_by_purpose.items():
        default_ref, selected_ref = persist_view_pair(
            f"purpose-{denied_purpose}",
            default_denied=False,
            selected_denied=True,
            selected_denied_purpose=denied_purpose,
        )
        assert default_ref.artifact_id == selected_ref.artifact_id
        default_responses = request_surfaces(default_ref, selected=False)
        selected_responses = request_surfaces(selected_ref, selected=True)
        assert set(route_gate_purposes) == set(default_responses) == set(selected_responses)
        for route_name, response in default_responses.items():
            assert response.status_code == 200, (
                denied_purpose,
                "default",
                route_name,
                response.status_code,
                response.text,
            )
        for route_name, response in selected_responses.items():
            denied = route_name in denied_routes
            assert response.status_code == (409 if denied else 200), (
                denied_purpose,
                route_name,
                response.status_code,
                response.text,
            )
            if denied:
                decision = response.json()["extensions"]["authority_surface_decision"]
                assert decision["purpose"] == denied_purpose
                assert denied_purpose in decision["may_not_use_for"]
                selected_contributor = next(
                    row
                    for row in decision["authority_contributors"]
                    if row["basis"] == "selected_manifest"
                )
                assert selected_contributor["authority_boundary_ref"] == (
                    f"boundary://purpose-{denied_purpose}-selected"
                )
                assert denied_purpose in selected_contributor["may_not_use_for"]

        conditional_selected_responses = request_surfaces(
            selected_ref,
            selected=True,
            headers={"if-none-match": "*"},
        )
        conditional_routes = {
            "manifest",
            "content",
            "content_raw",
            "lineage",
            "schema",
            "download",
        }
        for route_name, conditional_response in conditional_selected_responses.items():
            denied = route_name in denied_routes
            expected_conditional_status = (
                409 if denied else 304 if route_name in conditional_routes else 200
            )
            assert conditional_response.status_code == expected_conditional_status, (
                denied_purpose,
                "conditional",
                route_name,
                conditional_response.status_code,
                conditional_response.text,
            )
            if denied:
                decision = conditional_response.json()["extensions"]["authority_surface_decision"]
                assert decision["purpose"] == denied_purpose
                assert denied_purpose in decision["may_not_use_for"]

    selected_allows = persist_view_pair(
        "selected-raw-content-allows",
        default_denied=False,
        selected_denied=False,
    )[1]
    selected_allows_path = f"/api/v1/artifacts/{selected_allows.artifact_id}/content"
    selected_allows_query = {"manifest_profile_sha256": selected_allows.manifest_profile_sha256}
    selected_raw = _runtime_api_request(
        runtime_api_env,
        client.get,
        selected_allows_path,
        params=selected_allows_query,
        headers={"accept": "application/octet-stream"},
    )
    assert selected_raw.status_code == 200
    selected_raw_304 = _runtime_api_request(
        runtime_api_env,
        client.get,
        selected_allows_path,
        params=selected_allows_query,
        headers={
            "accept": "application/octet-stream",
            "if-none-match": selected_raw.headers["etag"],
        },
    )
    assert selected_raw_304.status_code == 304

    selected_runtime_deny = persist_view_pair(
        "selected-raw-content-denies-runtime",
        default_denied=False,
        selected_denied=True,
        selected_denied_purpose="runtime_closeout_authority",
    )[1]
    selected_raw_deny_304 = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"/api/v1/artifacts/{selected_runtime_deny.artifact_id}/content",
        params={"manifest_profile_sha256": selected_runtime_deny.manifest_profile_sha256},
        headers={
            "accept": "application/octet-stream",
            "if-none-match": "*",
        },
    )
    assert selected_raw_deny_304.status_code == 409
    assert (
        selected_raw_deny_304.json()["extensions"]["authority_surface_decision"]["purpose"]
        == "runtime_closeout_authority"
    )

    _, cached_profile = persist_view_pair(
        "json-cache-rotation-allowed",
        payload_label="json-cache-rotation-shared-content",
        default_denied=False,
        selected_denied=False,
    )
    cached_profile_path = f"/api/v1/artifacts/{cached_profile.artifact_id}/content"
    cached_profile_query = {"manifest_profile_sha256": cached_profile.manifest_profile_sha256}
    cached_profile_response = _runtime_api_request(
        runtime_api_env,
        client.get,
        cached_profile_path,
        params=cached_profile_query,
    )
    assert cached_profile_response.status_code == 200
    cached_profile_304 = _runtime_api_request(
        runtime_api_env,
        client.get,
        cached_profile_path,
        params=cached_profile_query,
        headers={"if-none-match": cached_profile_response.headers["etag"]},
    )
    assert cached_profile_304.status_code == 304

    _, current_denied_profile = persist_view_pair(
        "json-cache-rotation-denied",
        payload_label="json-cache-rotation-shared-content",
        default_denied=False,
        selected_denied=True,
        selected_denied_purpose="dashboard_display",
    )
    assert current_denied_profile.artifact_id == cached_profile.artifact_id
    assert current_denied_profile.manifest_profile_sha256 != (
        cached_profile.manifest_profile_sha256
    )
    current_profile_query = {
        "manifest_profile_sha256": current_denied_profile.manifest_profile_sha256
    }
    for if_none_match in ("*", cached_profile_response.headers["etag"]):
        current_profile_response = _runtime_api_request(
            runtime_api_env,
            client.get,
            cached_profile_path,
            params=current_profile_query,
            headers={"if-none-match": if_none_match},
        )
        assert current_profile_response.status_code == 409
        assert current_profile_response.json()["code"] == ("authority_surface_admission_blocked")
        decision = current_profile_response.json()["extensions"]["authority_surface_decision"]
        assert decision["purpose"] == "dashboard_display"
        selected_contributor = next(
            row for row in decision["authority_contributors"] if row["basis"] == "selected_manifest"
        )
        assert selected_contributor["authority_boundary_ref"] == (
            "boundary://json-cache-rotation-denied-selected"
        )

    malformed_envelope = persist_view_pair(
        "selected-malformed-envelope",
        default_denied=False,
        selected_denied=False,
        inline_denied=False,
        selected_envelope_kind="runtime.not_authority_envelope",
    )[1]
    malformed_response = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"/api/v1/artifacts/{malformed_envelope.artifact_id}/content",
        params={"manifest_profile_sha256": malformed_envelope.manifest_profile_sha256},
    )
    assert malformed_response.status_code == 409
    malformed_decision = malformed_response.json()["extensions"]["authority_surface_decision"]
    assert malformed_decision["reason"] == "selected_manifest_authority_resolution_failed"
    malformed_contributor = next(
        row
        for row in malformed_decision["authority_contributors"]
        if row["basis"] == "selected_manifest"
    )
    assert malformed_contributor["resolution_error"] == (
        "selected_manifest_authority_resolution_failed"
    )

    missing_envelope_id = "sha256:" + "f" * 64
    missing_envelope_link = ArtifactAuthorityInfo(
        authority_envelope_ref=missing_envelope_id,
        authority_envelope_manifest_profile_sha256=None,
        diagnostic_event_ref="sha256:" + "2" * 64,
        manifest_ref=f"cas-manifest://{missing_envelope_id}",
        payload_sha256="f" * 64,
    )
    missing_envelope = persist_view_pair(
        "selected-missing-envelope",
        default_denied=False,
        selected_denied=False,
        inline_denied=False,
        selected_authority_link=missing_envelope_link,
    )[1]
    missing_response = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"/api/v1/artifacts/{missing_envelope.artifact_id}/content",
        params={"manifest_profile_sha256": missing_envelope.manifest_profile_sha256},
    )
    assert missing_response.status_code == 409
    missing_decision = missing_response.json()["extensions"]["authority_surface_decision"]
    assert missing_decision["reason"] == "selected_manifest_authority_resolution_failed"
    missing_contributor = next(
        row
        for row in missing_decision["authority_contributors"]
        if row["basis"] == "selected_manifest"
    )
    assert missing_contributor["resolution_error"] == (
        "selected_manifest_authority_resolution_failed"
    )

    inline_permits = persist_view_pair(
        "inline-permits-selected-denies",
        default_denied=False,
        selected_denied=True,
        inline_denied=False,
    )
    inline_denies = persist_view_pair(
        "inline-denies-selected-permits",
        default_denied=True,
        selected_denied=False,
        inline_denied=True,
    )
    default_inline_permit, selected_inline_deny = inline_permits
    default_inline_deny, selected_inline_permit = inline_denies
    assert (
        _runtime_api_request(
            runtime_api_env,
            client.get,
            f"/api/v1/artifacts/{default_inline_permit.artifact_id}/content",
        ).status_code
        == 200
    )
    selected_inline_deny_response = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"/api/v1/artifacts/{selected_inline_deny.artifact_id}/content",
        params={"manifest_profile_sha256": selected_inline_deny.manifest_profile_sha256},
    )
    assert selected_inline_deny_response.status_code == 409
    selected_inline_decision = selected_inline_deny_response.json()["extensions"][
        "authority_surface_decision"
    ]
    assert selected_inline_decision["authority_boundary_ref"] == (
        "boundary://inline-permits-selected-denies-selected"
    )
    assert "dashboard_display" in selected_inline_decision["may_not_use_for"]
    selected_inline_contributor = next(
        row
        for row in selected_inline_decision["authority_contributors"]
        if row["basis"] == "selected_manifest"
    )
    assert selected_inline_contributor["authority_boundary_ref"] == (
        "boundary://inline-permits-selected-denies-selected"
    )
    default_inline_deny_response = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"/api/v1/artifacts/{default_inline_deny.artifact_id}/content",
    )
    assert default_inline_deny_response.status_code == 409
    default_inline_decision = default_inline_deny_response.json()["extensions"][
        "authority_surface_decision"
    ]
    assert default_inline_decision["authority_boundary_ref"] == (
        "boundary://inline-denies-selected-permits-default"
    )
    assert "dashboard_display" in default_inline_decision["may_not_use_for"]
    default_inline_contributors = {
        row["basis"]: row for row in default_inline_decision["authority_contributors"]
    }
    assert default_inline_contributors["base_surface"]["authority_boundary_ref"] == (
        "boundary://inline-inline-denies-selected-permits"
    )
    assert default_inline_contributors["selected_manifest"]["authority_boundary_ref"] == (
        "boundary://inline-denies-selected-permits-default"
    )
    upgraded = _runtime_api_request(
        runtime_api_env,
        client.get,
        f"/api/v1/artifacts/{selected_inline_permit.artifact_id}/content",
        params={"manifest_profile_sha256": selected_inline_permit.manifest_profile_sha256},
    )
    assert upgraded.status_code == 409
    assert upgraded.json()["code"] == "authority_surface_admission_blocked"
    upgraded_decision = upgraded.json()["extensions"]["authority_surface_decision"]
    assert upgraded_decision["status"] == "downgraded"
    assert upgraded_decision["reason"] == "authority_purpose_forbidden"
    assert upgraded_decision["authority_boundary_ref"] == (
        "boundary://inline-inline-denies-selected-permits"
    )
    upgraded_contributors = {
        row["basis"]: row for row in upgraded_decision["authority_contributors"]
    }
    assert upgraded_contributors["base_surface"]["status"] == "downgraded"
    assert upgraded_contributors["base_surface"]["authority_boundary_ref"] == (
        "boundary://inline-inline-denies-selected-permits"
    )
    assert "runtime_closeout_authority" in upgraded_contributors["base_surface"]["may_not_use_for"]
    assert upgraded_contributors["selected_manifest"]["status"] == "allowed"
    assert upgraded_contributors["selected_manifest"]["reason"] == (
        "authority_boundary_allows_surface_purpose"
    )
    assert upgraded_contributors["selected_manifest"]["authority_boundary_ref"] == (
        "boundary://inline-denies-selected-permits-selected"
    )
    assert (
        "runtime_closeout_authority"
        not in upgraded_contributors["selected_manifest"]["may_not_use_for"]
    )


def test_default_json_content_and_schema_carry_one_bounded_manifest_selection(
    runtime_api_env, monkeypatch
) -> None:
    runtime_context = runtime_api_env["app"].state.runtime_api_ctx
    store = runtime_context.store
    client = runtime_api_env["client"]
    tenant_id = runtime_api_env["tenant_a"]
    cell_id = runtime_api_env["cell_a"]
    payload = {"inspection_header_fixture": "clean"}
    ref, envelope_ref = _put_controlled_authority_profile_view(
        store,
        payload,
        boundary_id="boundary-header-selection",
        kind="test.inspection_header",
        schema_name="test.inspection_header",
        producer=ProducerInfo(component="polisyos.tests.inspection_header", version="1.0.0"),
        tenant_id=tenant_id,
        cell_id=cell_id,
    )
    artifact_id = str(ref.artifact_id)
    assert ref.manifest_profile_sha256 is not None
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        assert store.verify(ref).ok
        assert store.get_bytes(ref) == to_canonical_bytes(payload)
        manifest = store.get_manifest(ref)
    assert artifact_manifest_profile_sha256(manifest) == ref.manifest_profile_sha256

    # CAS ownership alone must not admit a subject absent a tenant-scoped run.
    assert runtime_context.run_index.get_artifact_tenant(artifact_id) is None
    path = f"/api/v1/artifacts/{artifact_id}/content"
    unlinked = _runtime_api_request(runtime_api_env, client.get, path)
    assert unlinked.status_code == 403, unlinked.text
    assert unlinked.json()["code"] == "artifact_tenant_unscoped"

    # The existing fixture owner writes and indexes the actual run/output link.
    _record_fixture_owner(
        store,
        envelope_ref,
        ref,
        tenant_id=tenant_id,
        cell_id=cell_id,
        runtime_api_env=runtime_api_env,
    )
    assert runtime_context.run_index.get_artifact_tenant(artifact_id) == tenant_id
    summaries, page = runtime_context.run_index.list_runs(
        limit=200, tenant_id=tenant_id, q="R_fixture_artifact_owner_"
    )
    assert page.next_cursor is None
    indexed_runs = [runtime_context.run_index.get_run(summary.run_id) for summary in summaries]
    assert any(
        run.details.tenant_id == tenant_id
        and run.details.cell_id == cell_id
        and any(
            output.artifact_id == ref.artifact_id
            and output.manifest_profile_sha256 == ref.manifest_profile_sha256
            for output in run.details.root_artifacts
        )
        for run in indexed_runs
    )
    linked = _runtime_api_request(runtime_api_env, client.get, path)
    assert linked.status_code == 200, linked.text
    assert linked.json()["artifact"]["preview"] == payload
    assert linked.json()["artifact"]["manifest_profile_sha256"] == ref.manifest_profile_sha256
    expected_selector = ArtifactID.model_validate(artifact_id)
    route_reader = artifact_routes.read_core_manifest_profile_bounded
    inspector_reader = inspector_module.read_core_manifest_profile_bounded
    semantic_reader = inspector_module._read_inspector_semantic_json
    route_reads: list[tuple[object, dict[str, object], object]] = []
    inspector_reads: list[object] = []
    semantic_headers: list[object] = []

    def observe_route(store, selector, **kwargs):
        result = route_reader(store, selector, **kwargs)
        route_reads.append((selector, dict(kwargs), result))
        return result

    def observe_inspector(store, selector, **kwargs):
        inspector_reads.append(selector)
        return inspector_reader(store, selector, **kwargs)

    def observe_semantic(store, selector, *, max_payload_bytes, manifest_read=None):
        semantic_headers.append(manifest_read)
        return semantic_reader(
            store, selector, max_payload_bytes=max_payload_bytes, manifest_read=manifest_read
        )

    monkeypatch.setattr(artifact_routes, "read_core_manifest_profile_bounded", observe_route)
    monkeypatch.setattr(inspector_module, "read_core_manifest_profile_bounded", observe_inspector)
    monkeypatch.setattr(inspector_module, "_read_inspector_semantic_json", observe_semantic)

    def carries_single_selected_header() -> bool:
        if len(route_reads) != 2 or len(semantic_headers) != 1 or inspector_reads:
            return False
        default_selector, default_options, default_read = route_reads[0]
        selected_selector, selected_options, selected_read = route_reads[1]
        return (
            default_selector == expected_selector
            and selected_selector == expected_selector
            and default_options
            == {
                "max_manifest_bytes": artifact_routes.INSPECTOR_MANIFEST_MAX_BYTES,
                "manifest_profile_sha256": None,
                "allow_profile_absent": True,
            }
            and selected_options
            == {
                "max_manifest_bytes": artifact_routes.INSPECTOR_MANIFEST_MAX_BYTES,
                "manifest_profile_sha256": artifact_manifest_profile_sha256(default_read.manifest),
                "allow_profile_absent": True,
            }
            and selected_read.manifest == default_read.manifest
            and artifact_manifest_profile_sha256(selected_read.manifest)
            == ref.manifest_profile_sha256
            and semantic_headers[0] is selected_read
        )

    for surface in ("content", "schema"):
        route_reads.clear()
        inspector_reads.clear()
        semantic_headers.clear()
        response = _runtime_api_request(
            runtime_api_env, client.get, f"/api/v1/artifacts/{artifact_id}/{surface}"
        )
        assert response.status_code == 200, response.text
        assert carries_single_selected_header()
        if surface == "content":
            assert response.json()["artifact"]["preview"] == payload
            assert (
                response.json()["artifact"]["manifest_profile_sha256"]
                == ref.manifest_profile_sha256
            )
        else:
            assert response.json()["schema"]["schema_name"] == "test.inspection_header"
            assert (
                response.json()["schema"]["manifest_profile_sha256"] == ref.manifest_profile_sha256
            )

    # Property-removal control: discard the carried selected header at the
    # actual semantic read. The response remains valid but the owner must do a
    # fresh bounded selection, which the invariant above must detect.
    def discard_header(store, selector, *, max_payload_bytes, manifest_read=None):
        return observe_semantic(store, selector, max_payload_bytes=max_payload_bytes)

    monkeypatch.setattr(inspector_module, "_read_inspector_semantic_json", discard_header)
    for surface in ("content", "schema"):
        route_reads.clear()
        inspector_reads.clear()
        semantic_headers.clear()
        response = _runtime_api_request(
            runtime_api_env, client.get, f"/api/v1/artifacts/{artifact_id}/{surface}"
        )
        assert response.status_code == 200, response.text
        assert len(inspector_reads) == 1
        assert not carries_single_selected_header()

    # Restore the carried header and verify the original sensitive fixture is refused.
    monkeypatch.setattr(inspector_module, "_read_inspector_semantic_json", observe_semantic)
    sensitive_id = runtime_api_env["workflow_report_artifact_id"]
    sensitive = _runtime_api_request(
        runtime_api_env, client.get, f"/api/v1/artifacts/{sensitive_id}/content"
    )
    assert sensitive.status_code == 409, sensitive.text
    assert sensitive.json()["code"] == "authority_surface_admission_blocked"
    decision = sensitive.json()["extensions"]["authority_surface_decision"]
    assert decision["reason"] == "secret_pii_surface_blocked"
    assert "keyed_secret" in decision["secret_pii_finding_kinds"]
    assert "should-not-leak" not in sensitive.text
