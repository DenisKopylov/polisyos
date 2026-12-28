from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from polisyos.core.artifacts.manifest import InputRef, SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.artifacts.write_contract import ArtifactWriteOptions
from polisyos.core.canon import CanonSpec
from polisyos.core.contracts.fabric import (
    DataSnapshotOwnerBound,
    DataSnapshotRef,
    DataViewRequestRef,
)
from polisyos.core.contracts.scientist import GovernanceReportRef, PolicyRequestFrameRef
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run.context import RunContext
from polisyos.ir.analytics.cross_graph import (
    EvidenceSourceKind,
    EvidenceSourceState,
    EvidenceSourceStatus,
)
from polisyos.ir.connectors import DataVersion, FetchResult, QualityTier, VersionStrategy
from polisyos.ir.model_layer.queries import DataViewRequest
from polisyos.lex.knowledge.types import (
    LegalFactResult,
    LegalSourceAnchor,
    LegalSourceBundle,
)
from polisyos.scientist.adapters.fabric_bridge import DefaultFabricPort
from polisyos.scientist.evidence.claims.head_index import build_default_claim_ledger_owner
from polisyos.scientist.evidence.claims.projections import project_governance_report_claims
from polisyos.scientist.governance.report import (
    GovernanceReport,
    GovernanceReportLinks,
    load_governance_report_artifact,
)
from polisyos.scientist.nodes.builtins.decide.build_decision_packet import BuildDecisionPacketNode
from polisyos.scientist.nodes.builtins.decide.decision_packet.builder import (
    __build_packet_payload__,
    _build_decision_packet_request,
)
from polisyos.scientist.nodes.builtins.planning.assemble_legal_candidate_pack import (
    AssembleLegalCandidatePackNode,
)
from polisyos.scientist.nodes.builtins.planning.expand_legal_source_pack import (
    ExpandLegalSourcePackNode,
)
from polisyos.scientist.nodes.builtins.planning.plan_policy_request import PlanPolicyRequestNode
from polisyos.scientist.nodes.builtins.planning.run_source_gap_review import RunSourceGapReviewNode
from polisyos.scientist.nodes.builtins.planning.run_source_verification import (
    RunSourceVerificationNode,
)
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_CROSS_GRAPH_EVIDENCE_PROFILE_REF,
    ARTIFACT_LEGAL_CANDIDATE_PACK_REF,
    ARTIFACT_LEGAL_SOURCE_PACK_REF,
    ARTIFACT_POLICY_REQUEST_FRAME_REF,
    ARTIFACT_SOURCE_VERIFICATION_REPORT_REF,
    ARTIFACT_VERIFIED_POLICY_REPORT_REF,
    INPUT_DATA_SNAPSHOT_REF,
    INPUT_REGISTRY_BUNDLE_REF,
    INPUT_TRINITY_BUNDLE_REF,
    REPORT_GOVERNANCE_REPORT_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.workflows.builder import run_policy_verified_workflow
from polisyos.scientist.validation.policy_verified import (
    LegalCandidatePack,
    LegalRetrievalStatus,
    LegalSourcePack,
    PolicyEvidenceLink,
    PolicyOption,
    PolicyOptionSet,
    PolicyRequestFrame,
    SourceCoverageGap,
    SourceVerificationReport,
    VerifiedLegalClaim,
    VerifiedPolicyReport,
    load_legal_candidate_pack,
    load_legal_source_pack,
    load_policy_request_frame,
    load_source_verification_report,
    persist_legal_candidate_pack,
    persist_legal_source_pack,
    persist_policy_request_frame,
    persist_source_verification_report,
    persist_verified_policy_report,
)
from polisyos.scientist.validation.policy_verified.service import (
    _build_legal_toolkit,
    _format_evidence_details,
    _load_cross_graph_profile,
    _load_research_intent,
    _maybe_verify_with_llm,
    _parse_json_object,
    assemble_legal_candidate_pack,
    build_policy_request_frame,
    build_verified_policy_report,
    draft_policy_option_set,
    expand_legal_source_pack,
    recover_source_gaps,
    verify_source_pack,
)


def _make_ctx(tmp_path, run_id: str) -> tuple[FileSystemCAS, ExecutionContext, object]:
    store = FileSystemCAS(tmp_path)
    registry_bundle = build_default_registry_bundle(store).bundle_ref
    run = RunContext.start(store=store, registry_bundle=registry_bundle, run_id=run_id)
    ctx = ExecutionContext(store=store, run=run, logger=logging.getLogger(run_id))
    return store, ctx, registry_bundle


def _persist_test_data_snapshot(store: FileSystemCAS, request_id: str) -> DataSnapshotRef:
    """Use the real Fabric producer with an explicit deterministic fixture source."""
    now = datetime(2026, 10, 15, tzinfo=UTC)

    def fetch_data(
        *,
        dataset_id: str,
        connector_id: str | None = None,
        constraints: dict[str, object] | None = None,
        registry: object | None = None,
    ) -> FetchResult[object]:
        del connector_id, constraints, registry
        return FetchResult(
            data=[{"dataset_id": dataset_id, "value": 0.5}],
            row_count=1,
            schema_id="e02.policy_verified.fixture",
            schema_version="1.0",
            version=DataVersion(
                strategy=VersionStrategy.TIMESTAMP,
                value=now.isoformat(),
                timestamp=now,
            ),
            fetched_at=now,
            source_updated_at=now,
            completeness=1.0,
            quality_tier=QualityTier.GOLD,
            quality_flags=frozenset(),
            bytes_transferred=64,
        )

    request_ref = store.put_json(
        DataViewRequest(
            schema_version="1.0",
            request_id=request_id,
            view_type="table",
            metrics=["policy_verified_fixture"],
        ),
        ArtifactWriteOptions(
            kind="ir.data_view_request",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.DataViewRequest", version="1.0"),
        ),
    )
    snapshot_ref = DefaultFabricPort(fetch_data=fetch_data).snapshot(
        store,
        DataViewRequestRef(artifact_id=request_ref.artifact_id),
    )
    manifest = store.get_manifest(snapshot_ref)
    assert manifest.artifact_schema == SchemaInfo(
        name=DataSnapshotOwnerBound.ARTIFACT_SCHEMA_NAME,
        version=DataSnapshotOwnerBound.ARTIFACT_SCHEMA_VERSION,
    )
    assert snapshot_ref.manifest_profile_sha256 is not None
    assert any(
        edge.role == "data_ref" and edge.manifest_profile_sha256 is not None
        for edge in manifest.inputs
    )
    return snapshot_ref


def _persist_test_governance_report(
    store: FileSystemCAS, report: GovernanceReport
) -> GovernanceReportRef:
    """Persist one controlled report through the governance producer ABI."""
    ref = store.put_json(
        report,
        PutOptions(
            kind="scientist.governance_report",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.scientist.GovernanceReport",
                version="1.0",
            ),
        ),
        return_selected_profile=True,
    )
    report_ref = GovernanceReportRef.model_validate(ref.model_dump(mode="python"))
    assert report_ref.manifest_profile_sha256 is not None
    assert store.get_manifest(report_ref).artifact_schema == SchemaInfo(
        name="polisyos.scientist.GovernanceReport",
        version="1.0",
    )
    return report_ref


def test_run_source_gap_review_keeps_recovered_fact_unresolved_without_semantic_proof(
    monkeypatch, tmp_path
) -> None:
    store, ctx, registry_bundle = _make_ctx(tmp_path, "R_policy_verified_gap_review")
    frame = PolicyRequestFrame(
        request_id="req-1",
        policy_question="Як змінити ліцензування перевізників?",
        jurisdiction="UA",
        jurisdiction_origin="jurisdiction",
        policy_domain="transport",
    )
    frame_ref = persist_policy_request_frame(store, frame)
    candidate_pack = LegalCandidatePack(request_id="req-1", queries=["ліцензування перевізників"])
    candidate_ref = persist_legal_candidate_pack(store, candidate_pack)
    source_pack = LegalSourcePack(
        request_id="req-1",
        source_bundles=[
            LegalSourceBundle(
                bundle_id="bundle-1",
                doc_id="doc-1",
                version_id="v-1",
                doc_name="Mock approval law",
                doc_reestr_code="123",
                source_family="approval_bundle",
                primary_anchors=[
                    LegalSourceAnchor(
                        doc_id="doc-1",
                        version_id="v-1",
                        anchor="art:1",
                        citation_label="стаття 1",
                        provision_text="Порядок видачі посвідчень встановлюється Кабінетом Міністрів України.",
                        struct_kind="article",
                        section_role="normative_unit",
                        legal_unit_subtype="approval_bundle",
                        route_class="reasoning",
                        context_prefix=["Розділ I"],
                    )
                ],
            )
        ],
    )
    source_ref = persist_legal_source_pack(store, source_pack)
    initial_report = SourceVerificationReport(
        request_id="req-1",
        verified_claims=[],
        unresolved_critical_gaps=[
            SourceCoverageGap(
                gap_id="gap-1",
                category="bundle_without_claims",
                description="No verified claim extracted for approval bundle.",
                severity="critical",
                related_bundle_ids=["bundle-1"],
                suggested_queries=["порядок видачі посвідчень встановлюється"],
            )
        ],
        verification_cycles_completed=1,
        needs_expert_review=True,
    )
    report_ref = persist_source_verification_report(store, initial_report)

    class _RecoveryToolkit:
        def assemble_legal_candidate_pack(
            self, query, *, jurisdiction="UA", domain=None, as_of=None
        ):
            del jurisdiction, domain, as_of
            return LegalCandidatePack(
                request_id="req-1",
                queries=[query],
                fact_hits=[
                    LegalFactResult(
                        fact_id="lf-recovered",
                        subject_name="Кабінет Міністрів України",
                        predicate="establishes_order",
                        object_name="видача посвідчень",
                        fact_text="Порядок видачі посвідчень встановлюється Кабінетом Міністрів України.",
                        confidence=0.91,
                        norm_type="procedure",
                        norm_type_canon="procedure",
                        source_quote_uk="Порядок видачі посвідчень встановлюється Кабінетом Міністрів України.",
                        trust_tier="grounded_fact",
                        grounding_status="exact_quote",
                        canonical_status="canonicalized",
                        legal_unit_subtype="approval_bundle",
                        route_class="reasoning",
                        doc_id="doc-1",
                        version_id="v-1",
                        jurisdiction="UA",
                        top_domain="transport",
                        doc_name="Mock approval law",
                        doc_reestr_code="123",
                        provision_anchor="art:1",
                        provision_citation="стаття 1",
                        similarity=0.98,
                    )
                ],
            )

        def expand_legal_source_pack(
            self, candidate_pack, *, max_source_docs=120, max_reference_hops=2
        ):
            del max_source_docs, max_reference_hops
            return LegalSourcePack(
                request_id=candidate_pack.request_id,
                source_bundles=[
                    LegalSourceBundle(
                        bundle_id="bundle-1",
                        doc_id="doc-1",
                        version_id="v-1",
                        doc_name="Mock approval law",
                        doc_reestr_code="123",
                        source_family="approval_bundle",
                        primary_anchors=source_pack.source_bundles[0].primary_anchors,
                        candidate_fact_ids=["lf-recovered"],
                    )
                ],
            )

    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._build_legal_toolkit",
        lambda ctx_arg, state_arg: _RecoveryToolkit(),
    )
    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service.create_traced_gateway_client",
        lambda **kwargs: None,
    )

    state = ExperimentState(
        run_id="R_policy_verified_gap_review",
        inputs={INPUT_REGISTRY_BUNDLE_REF: registry_bundle},
        policy_request_ref=frame_ref,
        legal_candidate_pack_ref=candidate_ref,
        legal_source_pack_ref=source_ref,
        source_verification_report_ref=report_ref,
        artifacts_index={
            ARTIFACT_POLICY_REQUEST_FRAME_REF: frame_ref,
            ARTIFACT_LEGAL_CANDIDATE_PACK_REF: candidate_ref,
            ARTIFACT_LEGAL_SOURCE_PACK_REF: source_ref,
            ARTIFACT_SOURCE_VERIFICATION_REPORT_REF: report_ref,
        },
        params={"verification_cycles_completed": 1, "max_gap_review_calls": 10},
    )

    outcome = RunSourceGapReviewNode().execute(ctx, state)
    assert outcome.status == "ok"
    assert outcome.state.params["verification_cycles_completed"] == 2
    assert outcome.state.params["needs_expert_review"] is True

    updated_candidate_pack = load_legal_candidate_pack(
        store, outcome.state.legal_candidate_pack_ref
    )
    assert "порядок видачі посвідчень встановлюється" in updated_candidate_pack.queries
    updated_report = load_source_verification_report(
        store, outcome.state.source_verification_report_ref
    )
    assert updated_report.verified_claims == []
    assert updated_report.needs_expert_review is True
    assert any(gap.gap_id == "gap-1" for gap in updated_report.unresolved_critical_gaps)
    assert any(
        gap.category == "semantic_relation_verification_missing"
        and "semantic_relation_verification_not_established" in gap.description
        for gap in updated_report.unresolved_critical_gaps
    )


def test_build_decision_packet_does_not_reissue_legacy_verified_claims(tmp_path) -> None:
    store, ctx, registry_bundle = _make_ctx(tmp_path, "R_policy_verified_packet")
    trinity_ref = store.put_json(
        {"trinity": {"interventions": []}},
        PutOptions(
            kind="ir.trinity_bundle",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.TrinityBundle", version="1.0"),
        ),
    )
    data_snapshot_ref = _persist_test_data_snapshot(store, "req_policy_verified_packet")
    from polisyos.core.canon import CanonSpec
    from polisyos.core.contracts.scientist import SourceVerificationReportRef

    legacy = SourceVerificationReport(
        schema_version="1.0",
        verifier_disagreement_rate=0.0,
        request_id="req-2",
        verified_claims=[
            VerifiedLegalClaim(
                claim_id="claim-1",
                bundle_id="bundle-1",
                doc_id="doc-1",
                version_id="v-1",
                anchor="art:1",
                citation_label="стаття 1",
                claim_type="obligation",
                claim_text="Ліцензія є обов'язковою.",
                quote="Ліцензія є обов'язковою.",
                confidence=0.94,
            )
        ],
        verified_claim_citation_coverage_pct=100.0,
        verification_cycles_completed=2,
    )
    with pytest.raises(ValueError, match="historical_source_verification_report_read_only"):
        persist_source_verification_report(store, legacy)
    selected = store.put_json(
        legacy,
        PutOptions(
            kind="scientist.source_verification_report",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.scientist.SourceVerificationReport", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    verification_ref = SourceVerificationReportRef.model_validate(selected.model_dump())
    verified_policy_ref = persist_verified_policy_report(
        store,
        VerifiedPolicyReport(
            request_id="req-2",
            executive_summary="Verified policy summary",
            verified_findings=["Ліцензія є обов'язковою. [стаття 1]"],
            hypotheses=["Можливе пом'якшення вимог для пілотного режиму."],
            missing_evidence=["Потрібно окремо перевірити додаток 2."],
            intervention_legal_basis_map={"verified_option_1": ["стаття 1"]},
        ),
    )
    governance_report = GovernanceReport(
        verdict="approve",
        issues=[],
        links=GovernanceReportLinks(
            source_verification_report_ref=verification_ref,
            verified_policy_report_ref=verified_policy_ref,
        ),
    )
    claims_candidate = project_governance_report_claims(
        governance_report,
        run_id="R_policy_verified_packet",
        source_artifact_refs=[verification_ref, verified_policy_ref],
    )
    claims_ref = build_default_claim_ledger_owner(store=store).persist_candidate_ledger(
        ledger=claims_candidate
    )
    governance_report = governance_report.model_copy(
        update={
            "links": governance_report.links.model_copy(update={"claims_ref": claims_ref}),
        }
    )
    governance_ref = _persist_test_governance_report(store, governance_report)
    reopened_governance_report = load_governance_report_artifact(store, governance_ref)
    assert reopened_governance_report.links == governance_report.links
    assert reopened_governance_report.links.claims_ref == claims_ref

    state = ExperimentState(
        run_id="R_policy_verified_packet",
        inputs={
            INPUT_TRINITY_BUNDLE_REF: trinity_ref,
            INPUT_REGISTRY_BUNDLE_REF: registry_bundle,
            INPUT_DATA_SNAPSHOT_REF: data_snapshot_ref,
        },
        artifacts_index={
            ARTIFACT_SOURCE_VERIFICATION_REPORT_REF: verification_ref,
            ARTIFACT_VERIFIED_POLICY_REPORT_REF: verified_policy_ref,
        },
        reports_index={REPORT_GOVERNANCE_REPORT_REF: governance_ref},
    )

    outcome = BuildDecisionPacketNode().execute(ctx, state)
    assert outcome.status == "fail"
    assert outcome.error.code == "governance_report_not_established"
    assert not outcome.artifacts
    # Inspect the actual pre-publication projection with the unbound governance
    # input removed. This cannot authorize packet publication.
    preview = state.model_copy(update={"reports_index": {}})
    payload, governance = __build_packet_payload__(
        ctx, preview, _build_decision_packet_request(ctx, preview)
    )
    assert governance is None

    historical = load_source_verification_report(store, verification_ref)
    assert historical.schema_version == "1.0"
    assert historical.verifier_disagreement_rate == 0.0
    assert historical.verified_claims[0].claim_id == "claim-1"
    assert historical.verified_claim_citation_coverage_pct == 100.0
    assert payload["legal_verification"]["verified_claim_count"] == 0
    assert payload["legal_verification"]["verification_cycles_completed"] == 2
    assert payload["legal_verification"]["citation_coverage_pct"] == 0.0
    assert payload["legal_verification"]["needs_expert_review"] is True
    (gap,) = payload["source_coverage"]["unresolved_critical_gaps"]
    assert gap["category"] == "semantic_relation_verification_missing"
    assert gap["related_bundle_ids"] == ["bundle-1"]
    assert payload["source_coverage"]["verifier_disagreement_rate"] is None
    assert payload["source_coverage"]["verifier_disagreement_status"] == "not_established"
    assert payload["policy_answer"] is None
    assert payload["verified_findings"] == []
    assert payload["hypotheses"] == []
    assert payload["intervention_legal_basis_map"] == {}
    assert "verified_policy_report_currentness_not_established" in {
        entry["reason"] for entry in payload["degraded_paths"]
    }
    outline = {entry["section_id"]: entry for entry in payload["document_outline"]}
    assert "policy_answer" not in outline
    assert payload["governance"] is None
    assert outline["policy_summary"]["section_type"] == "intervention"
    assert outline["governance"]["section_type"] == "governance"


def test_build_decision_packet_records_degraded_paths_for_invalid_policy_verification_artifacts(
    tmp_path,
) -> None:
    store, ctx, registry_bundle = _make_ctx(tmp_path, "R_policy_verified_packet_degraded")
    trinity_ref = store.put_json(
        {"trinity": {"interventions": []}},
        PutOptions(
            kind="ir.trinity_bundle",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.TrinityBundle", version="1.0"),
        ),
    )
    data_snapshot_ref = _persist_test_data_snapshot(
        store,
        "req_policy_verified_packet_degraded",
    )
    governance_ref = _persist_test_governance_report(
        store,
        GovernanceReport(verdict="approve", issues=[]),
    )
    invalid_verification_ref = store.put_json(
        ["invalid"],
        PutOptions(kind="scientist.source_verification_report", media_type="application/json"),
    )
    invalid_verified_policy_ref = store.put_json(
        ["invalid"],
        PutOptions(kind="scientist.verified_policy_report", media_type="application/json"),
    )

    state = ExperimentState(
        run_id="R_policy_verified_packet_degraded",
        inputs={
            INPUT_TRINITY_BUNDLE_REF: trinity_ref,
            INPUT_REGISTRY_BUNDLE_REF: registry_bundle,
            INPUT_DATA_SNAPSHOT_REF: data_snapshot_ref,
        },
        artifacts_index={
            ARTIFACT_SOURCE_VERIFICATION_REPORT_REF: invalid_verification_ref,
            ARTIFACT_VERIFIED_POLICY_REPORT_REF: invalid_verified_policy_ref,
        },
        reports_index={REPORT_GOVERNANCE_REPORT_REF: governance_ref},
    )

    outcome = BuildDecisionPacketNode().execute(ctx, state)
    assert outcome.status == "fail"
    assert outcome.error.code == "governance_report_not_established"
    assert not outcome.artifacts
    # Inspect the actual pre-publication projection with the unbound governance
    # input removed. This cannot authorize packet publication.
    preview = state.model_copy(update={"reports_index": {}})
    payload, governance = __build_packet_payload__(
        ctx, preview, _build_decision_packet_request(ctx, preview)
    )
    assert governance is None
    degraded_reasons = {item["reason"] for item in payload["degraded_paths"]}

    assert payload["legal_verification"] is None
    assert payload["source_coverage"] is None
    assert payload["policy_answer"] is None
    assert payload["verified_findings"] == []
    assert payload["hypotheses"] == []
    assert payload["intervention_legal_basis_map"] == {}
    assert {
        "source_verification_report_load_failed",
        "verified_policy_report_currentness_not_established",
    }.issubset(degraded_reasons)
    assert payload["diagnostics_summary"]["degraded_path_count"] >= 2


def test_build_legal_toolkit_uses_nested_evidence_sources(monkeypatch, tmp_path) -> None:
    _, ctx, registry_bundle = _make_ctx(tmp_path, "R_policy_verified_sources")
    legal_db_path = tmp_path / "legal.duckdb"
    legal_db_path.write_text("", encoding="utf-8")
    captured: dict[str, object] = {}

    class FakeLegalKnowledgeGraph:
        def __init__(self, *, db_path, index_dir, openai_api_key=None) -> None:
            captured["db_path"] = db_path
            captured["index_dir"] = index_dir
            captured["openai_api_key"] = openai_api_key

    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service.LegalKnowledgeGraph",
        FakeLegalKnowledgeGraph,
    )

    state = ExperimentState(
        run_id="R_policy_verified_sources",
        inputs={INPUT_REGISTRY_BUNDLE_REF: registry_bundle},
        params={"evidence_sources": {"legal_db_path": str(legal_db_path)}},
    )

    toolkit = _build_legal_toolkit(ctx, state)

    assert toolkit is not None
    assert captured["db_path"] == legal_db_path
    assert captured["index_dir"] == legal_db_path.parent


def test_load_research_intent_assertion_is_not_swallowed(monkeypatch, tmp_path) -> None:
    store, _, _ = _make_ctx(tmp_path, "R_policy_verified_intent_assert")

    def _boom(*args, **kwargs):
        del args, kwargs
        raise AssertionError("intent-ref-broken")

    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service.ResearchIntentRef.model_validate",
        _boom,
    )

    with pytest.raises(AssertionError, match="intent-ref-broken"):
        _load_research_intent(store, {})


def test_build_legal_toolkit_assertion_is_not_swallowed(monkeypatch, tmp_path) -> None:
    _, ctx, registry_bundle = _make_ctx(tmp_path, "R_policy_verified_toolkit_assert")
    legal_db_path = tmp_path / "legal.duckdb"
    legal_db_path.write_text("", encoding="utf-8")

    def _boom(*args, **kwargs):
        del args, kwargs
        raise AssertionError("legal-toolkit-broken")

    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service.LegalKnowledgeGraph",
        _boom,
    )

    state = ExperimentState(
        run_id="R_policy_verified_toolkit_assert",
        inputs={INPUT_REGISTRY_BUNDLE_REF: registry_bundle},
        params={"evidence_sources": {"legal_db_path": str(legal_db_path)}},
    )

    with pytest.raises(AssertionError, match="legal-toolkit-broken"):
        _build_legal_toolkit(ctx, state)


def test_load_cross_graph_profile_assertion_is_not_swallowed(monkeypatch, tmp_path) -> None:
    store, _, _ = _make_ctx(tmp_path, "R_policy_verified_profile_assert")
    profile_ref = store.put_json(
        {"broken": True},
        PutOptions(kind="scientist.cross_graph_evidence_profile", media_type="application/json"),
    )
    state = ExperimentState(
        run_id="R_policy_verified_profile_assert",
        artifacts_index={ARTIFACT_CROSS_GRAPH_EVIDENCE_PROFILE_REF: profile_ref},
    )

    def _boom(*args, **kwargs):
        del args, kwargs
        raise AssertionError("cross-graph-profile-broken")

    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service.CrossGraphEvidenceProfile.model_validate",
        _boom,
    )

    with pytest.raises(AssertionError, match="cross-graph-profile-broken"):
        _load_cross_graph_profile(store, state)


def test_parse_json_object_assertion_is_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args, **kwargs):
        del args, kwargs
        raise AssertionError("json-parse-broken")

    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service.extract_llm_json_object",
        _boom,
    )

    with pytest.raises(AssertionError, match="json-parse-broken"):
        _parse_json_object(json.dumps({"ok": True}))


def test_parse_json_object_accepts_think_prefixed_json() -> None:
    assert _parse_json_object('<think>legal reasoning</think>{"ok":true}') == {"ok": True}


def test_parse_json_object_returns_none_when_no_object_exists() -> None:
    assert _parse_json_object("no legal-verifier object exists") is None


def test_maybe_verify_with_llm_assertion_is_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FailingClient:
        async def generate(self, **kwargs):
            del kwargs
            raise AssertionError("llm-verifier-broken")

    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service.create_traced_gateway_client",
        lambda **kwargs: _FailingClient(),
    )

    source_pack = LegalSourcePack(
        request_id="req-assert",
        source_bundles=[
            LegalSourceBundle(
                bundle_id="bundle-assert",
                doc_id="doc-assert",
                version_id="v-1",
                doc_name="Mock law",
                source_family="approval_bundle",
            )
        ],
    )

    with pytest.raises(AssertionError, match="llm-verifier-broken"):
        _maybe_verify_with_llm(
            state=ExperimentState(run_id="R_policy_verified_llm_assert"),
            frame=PolicyRequestFrame(
                request_id="req-assert",
                policy_question="Чи потрібна ліцензія?",
                jurisdiction="UA",
                jurisdiction_origin="jurisdiction",
            ),
            source_pack=source_pack,
        )


def test_assemble_legal_candidate_pack_surfaces_typed_degraded_legal_status(tmp_path) -> None:
    _, ctx, registry_bundle = _make_ctx(tmp_path, "R_policy_verified_degraded")
    frame = PolicyRequestFrame(
        request_id="req-degraded",
        policy_question="Як змінити ліцензування перевізників?",
        jurisdiction="UA",
        jurisdiction_origin="jurisdiction",
        policy_domain="transport",
    )
    state = ExperimentState(
        run_id="R_policy_verified_degraded",
        inputs={INPUT_REGISTRY_BUNDLE_REF: registry_bundle},
        params={},
    )

    pack = assemble_legal_candidate_pack(ctx, state, frame)

    assert pack.fact_hits == []
    assert pack.source_statuses["legal"].status.value == "missing_config"
    assert pack.legal_retrieval_status[0].search_mode is None
    assert pack.legal_retrieval_status[0].limitation_code == (
        "legal_graph_unavailable:missing_config"
    )
    assert "legal_graph_unavailable:missing_config" in pack.notes


def test_missing_jurisdiction_is_preserved_and_blocks_legal_lookup(monkeypatch, tmp_path) -> None:
    _, ctx, registry_bundle = _make_ctx(tmp_path, "R_policy_verified_missing_jurisdiction")
    state = ExperimentState(
        run_id="R_policy_verified_missing_jurisdiction",
        inputs={INPUT_REGISTRY_BUNDLE_REF: registry_bundle},
        params={"policy_question": "Can a municipality set this eligibility rule?"},
    )

    frame = build_policy_request_frame(ctx, state)
    assert frame.jurisdiction is None
    assert frame.jurisdiction_origin is None
    assert frame.schema_version == "1.1"

    def unexpected_toolkit(*args, **kwargs):
        raise AssertionError("legal lookup must not run without a jurisdiction")

    def unexpected_verifier(**kwargs):
        raise AssertionError("legal verification must not run without a jurisdiction")

    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._build_legal_toolkit",
        unexpected_toolkit,
    )
    candidate = assemble_legal_candidate_pack(ctx, state, frame)
    assert candidate.fact_hits == []
    assert candidate.provision_hits == []
    assert candidate.legal_retrieval_status[0].limitation_code == (
        "policy_request_jurisdiction_missing"
    )
    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._maybe_verify_with_llm",
        unexpected_verifier,
    )
    source_pack = expand_legal_source_pack(ctx, state, candidate, frame)
    assert source_pack.source_bundles == []
    assert source_pack.unresolved_anchor_hints == ["policy_request_jurisdiction_missing"]
    report = verify_source_pack(ctx, state, frame, candidate, source_pack)
    assert report.unresolved_critical_gaps[0].category == "policy_request_jurisdiction_missing"
    _, _, recovered_report = recover_source_gaps(
        ctx,
        state,
        frame,
        candidate,
        source_pack,
        report,
    )
    assert "recovery_skipped_jurisdiction_missing" in recovered_report.notes
    assert recovered_report.needs_expert_review


def test_legacy_default_jurisdiction_cannot_authorize_new_legal_work(monkeypatch, tmp_path) -> None:
    _, ctx, _ = _make_ctx(tmp_path, "R_policy_verified_legacy_jurisdiction")
    frame = PolicyRequestFrame.model_validate(
        {
            "schema_version": "1.0",
            "request_id": "req-legacy-default",
            "policy_question": "Can a municipality set this eligibility rule?",
        }
    )
    state = ExperimentState(run_id="R_policy_verified_legacy_jurisdiction")

    def unexpected(*args, **kwargs):
        raise AssertionError("legacy jurisdiction provenance must stop legal processing")

    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._build_legal_toolkit",
        unexpected,
    )
    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._baseline_verified_claims",
        unexpected,
    )
    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._maybe_verify_with_llm",
        unexpected,
    )

    candidate = assemble_legal_candidate_pack(ctx, state, frame)
    source = expand_legal_source_pack(ctx, state, candidate, frame)
    report = verify_source_pack(ctx, state, frame, candidate, source)

    assert frame.jurisdiction == "UA"
    assert frame.jurisdiction_origin == "legacy_schema_default"
    assert candidate.legal_retrieval_status[0].limitation_code == (
        "policy_request_jurisdiction_origin_not_established"
    )
    assert source.unresolved_anchor_hints == ["policy_request_jurisdiction_origin_not_established"]
    assert report.unresolved_critical_gaps[0].category == (
        "policy_request_jurisdiction_origin_not_established"
    )
    assert "baseline_not_run" in report.notes


def test_missing_jurisdiction_blocks_persisted_policy_source_chain(monkeypatch, tmp_path) -> None:
    store, ctx, registry_bundle = _make_ctx(
        tmp_path, "R_policy_verified_missing_jurisdiction_chain"
    )

    def unexpected(*args, **kwargs):
        raise AssertionError("unknown jurisdiction must stop legal source processing")

    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._build_legal_toolkit",
        unexpected,
    )
    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._maybe_verify_with_llm",
        unexpected,
    )
    state = ExperimentState(
        run_id="R_policy_verified_missing_jurisdiction_chain",
        inputs={INPUT_REGISTRY_BUNDLE_REF: registry_bundle},
        params={"policy_question": "Can a municipality set this eligibility rule?"},
    )

    planned = PlanPolicyRequestNode().execute(ctx, state)
    assembled = AssembleLegalCandidatePackNode().execute(ctx, planned.state)
    expanded = ExpandLegalSourcePackNode().execute(ctx, assembled.state)
    verified = RunSourceVerificationNode().execute(ctx, expanded.state)

    assert verified.state.policy_request_ref is not None
    assert verified.state.legal_candidate_pack_ref is not None
    assert verified.state.legal_source_pack_ref is not None
    assert verified.state.source_verification_report_ref is not None
    source_pack = load_legal_source_pack(ctx.store, verified.state.legal_source_pack_ref)
    report = load_source_verification_report(
        ctx.store, verified.state.source_verification_report_ref
    )
    assert source_pack.source_bundles == []
    assert "policy_request_jurisdiction_missing" in source_pack.notes
    assert report.unresolved_critical_gaps[0].category == "policy_request_jurisdiction_missing"
    assert report.needs_expert_review

    source_manifest = store.get_manifest(verified.state.legal_source_pack_ref)
    assert any(
        edge.role == "policy_request_frame"
        and edge.artifact_id == verified.state.policy_request_ref.artifact_id
        for edge in source_manifest.inputs
    )


def test_live_verified_workflow_does_not_infer_ua_from_missing_scope(monkeypatch, tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    registry_bundle = build_default_registry_bundle(store, return_selected_profile=True).bundle_ref
    trinity_ref = store.put_json(
        {"problem_frame": {}, "policy_spec": {}, "model_spec": {}},
        PutOptions(
            kind="ir.trinity_bundle",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.TrinityBundle", version="1.0"),
        ),
        return_selected_profile=True,
    )
    data_snapshot_ref = _persist_test_data_snapshot(
        store, "req_policy_verified_live_missing_jurisdiction"
    )

    def unexpected(*args, **kwargs):
        raise AssertionError("unknown jurisdiction must stop legal retrieval and verification")

    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._build_legal_toolkit",
        unexpected,
    )
    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._maybe_verify_with_llm",
        unexpected,
    )

    def execute_legal_entrypoint(executor, workflow, state):
        del workflow
        assert "policy_request_jurisdiction" not in state.params
        planned = PlanPolicyRequestNode().execute(executor._ctx, state)
        assembled = AssembleLegalCandidatePackNode().execute(executor._ctx, planned.state)
        expanded = ExpandLegalSourcePackNode().execute(executor._ctx, assembled.state)
        verified = RunSourceVerificationNode().execute(executor._ctx, expanded.state)
        return SimpleNamespace(state=verified.state)

    monkeypatch.setattr(
        "polisyos.scientist.orchestration.engine.executor.WorkflowExecutor.execute",
        execute_legal_entrypoint,
    )
    monkeypatch.setattr(
        "polisyos.scientist.orchestration.workflows.builder._attach_foundry_method_report_if_required",
        lambda result, *, store: result,
    )

    result = run_policy_verified_workflow(
        ExperimentState(
            run_id="R_policy_verified_live_missing_jurisdiction",
            inputs={
                INPUT_REGISTRY_BUNDLE_REF: registry_bundle,
                INPUT_TRINITY_BUNDLE_REF: trinity_ref,
                INPUT_DATA_SNAPSHOT_REF: data_snapshot_ref,
            },
            params={"policy_question": "Can this authority issue the requested permit?"},
        ),
        store=store,
    )

    assert "policy_request_jurisdiction" not in result.state.params
    frame = load_policy_request_frame(store, result.state.policy_request_ref)
    report = load_source_verification_report(store, result.state.source_verification_report_ref)
    assert frame.jurisdiction is None
    assert frame.jurisdiction_origin is None
    assert report.unresolved_critical_gaps[0].category == "policy_request_jurisdiction_missing"
    assert report.verification_cycles_completed == 0
    assert "baseline_not_run" in report.notes
    assert "llm_verification_not_run" in report.notes


def test_stale_source_pack_is_rebuilt_and_stale_candidate_blocks_before_verification(
    monkeypatch, tmp_path
) -> None:
    store, ctx, registry_bundle = _make_ctx(tmp_path, "R_policy_verified_stale_scope")
    frame_a = PolicyRequestFrame(
        request_id="req-ua",
        policy_question="Can this authority issue a local permit?",
        jurisdiction="UA",
        jurisdiction_origin="jurisdiction",
    )
    frame_a_ref = persist_policy_request_frame(store, frame_a)
    candidate_pack = LegalCandidatePack(request_id=frame_a.request_id)
    candidate_ref = persist_legal_candidate_pack(
        store,
        candidate_pack,
        inputs=[
            InputRef(
                artifact_id=frame_a_ref.artifact_id,
                manifest_profile_sha256=frame_a_ref.manifest_profile_sha256,
                role="policy_request_frame",
            )
        ],
    )
    source_ref = persist_legal_source_pack(
        store,
        LegalSourcePack(request_id=frame_a.request_id),
        inputs=[
            InputRef(
                artifact_id=candidate_ref.artifact_id,
                manifest_profile_sha256=candidate_ref.manifest_profile_sha256,
                role="legal_candidate_pack",
            ),
            InputRef(
                artifact_id=frame_a_ref.artifact_id,
                manifest_profile_sha256=frame_a_ref.manifest_profile_sha256,
                role="policy_request_frame",
            ),
        ],
    )
    frame_b_ref = persist_policy_request_frame(
        store,
        PolicyRequestFrame(
            request_id="req-de",
            policy_question="Can this authority issue a local permit?",
            jurisdiction="DE",
            jurisdiction_origin="jurisdiction",
        ),
    )
    state = ExperimentState(
        run_id="R_policy_verified_stale_scope",
        inputs={INPUT_REGISTRY_BUNDLE_REF: registry_bundle},
        policy_request_ref=frame_b_ref,
        legal_candidate_pack_ref=candidate_ref,
        legal_source_pack_ref=source_ref,
        artifacts_index={
            ARTIFACT_POLICY_REQUEST_FRAME_REF: frame_b_ref,
            ARTIFACT_LEGAL_CANDIDATE_PACK_REF: candidate_ref,
            ARTIFACT_LEGAL_SOURCE_PACK_REF: source_ref,
        },
    )

    def unexpected(*args, **kwargs):
        raise AssertionError("stale source inputs must stop before verification")

    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._baseline_verified_claims",
        unexpected,
    )
    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._maybe_verify_with_llm",
        unexpected,
    )
    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._build_legal_toolkit",
        lambda _ctx, _state: None,
    )

    assembled = AssembleLegalCandidatePackNode().execute(ctx, state)
    assert assembled.state.legal_candidate_pack_ref is not None
    assert assembled.state.legal_candidate_pack_ref.artifact_id != candidate_ref.artifact_id
    assert store.get_manifest(assembled.state.legal_candidate_pack_ref).inputs[0].artifact_id == (
        frame_b_ref.artifact_id
    )

    expanded = ExpandLegalSourcePackNode().execute(ctx, state)
    assert expanded.state.legal_source_pack_ref is not None
    assert expanded.state.legal_source_pack_ref.artifact_id != source_ref.artifact_id
    rebuilt_source = load_legal_source_pack(store, expanded.state.legal_source_pack_ref)
    assert "policy_request_frame_mismatch" in rebuilt_source.notes
    rebuilt_manifest = store.get_manifest(expanded.state.legal_source_pack_ref)
    assert any(
        edge.role == "policy_request_frame" and edge.artifact_id == frame_b_ref.artifact_id
        for edge in rebuilt_manifest.inputs
    )

    verified = RunSourceVerificationNode().execute(ctx, expanded.state)
    report = load_source_verification_report(store, verified.state.source_verification_report_ref)
    assert report.unresolved_critical_gaps[0].category == "legal_candidate_pack_input_mismatch"
    assert "baseline_not_run" in report.notes
    assert "llm_verification_not_run" in report.notes


def test_explicit_jurisdiction_is_preserved_in_policy_request_frame(tmp_path) -> None:
    _, ctx, registry_bundle = _make_ctx(tmp_path, "R_policy_verified_explicit_jurisdiction")
    state = ExperimentState(
        run_id="R_policy_verified_explicit_jurisdiction",
        inputs={INPUT_REGISTRY_BUNDLE_REF: registry_bundle},
        params={
            "policy_question": "Can a municipality set this eligibility rule?",
            "jurisdiction": "DE",
        },
    )

    frame = build_policy_request_frame(ctx, state)

    assert frame.jurisdiction == "DE"
    assert frame.jurisdiction_origin == "jurisdiction"

    explicit_ua = state.model_copy(
        update={"params": {**state.params, "policy_request_jurisdiction": "UA"}}
    )
    ua_frame = build_policy_request_frame(ctx, explicit_ua)
    assert ua_frame.jurisdiction == "UA"
    assert ua_frame.jurisdiction_origin == "policy_request_jurisdiction"


def test_policy_request_frame_preserves_legacy_jurisdiction_replay(tmp_path) -> None:
    old_implicit = PolicyRequestFrame.model_validate(
        {"schema_version": "1.0", "request_id": "old-implicit", "policy_question": "Q"}
    )
    old_unknown = PolicyRequestFrame.model_validate(
        {
            "schema_version": "1.0",
            "request_id": "old-unknown",
            "policy_question": "Q",
            "jurisdiction": None,
        }
    )
    old_explicit = PolicyRequestFrame.model_validate(
        {
            "schema_version": "1.0",
            "request_id": "old-explicit",
            "policy_question": "Q",
            "jurisdiction": "DE",
        }
    )
    direct_frame = PolicyRequestFrame(
        request_id="direct-frame",
        policy_question="Q",
        jurisdiction="DE",
    )

    assert old_implicit.jurisdiction == "UA"
    assert old_implicit.jurisdiction_origin == "legacy_schema_default"
    assert old_unknown.jurisdiction is None
    assert old_unknown.jurisdiction_origin is None
    assert old_explicit.jurisdiction_origin == "legacy_unattributed"
    assert direct_frame.jurisdiction_origin == "direct_frame_unattributed"

    store = FileSystemCAS(tmp_path)
    legacy_wire = {
        "schema_version": "1.0",
        "request_id": "old-implicit",
        "policy_question": "Q",
        "jurisdiction": "UA",
        "as_of": None,
        "policy_domain": None,
        "target_context": {},
        "evaluation_criteria": [],
        "goals": [],
        "constraints": [],
        "notes": [],
    }
    legacy_ref = store.put_json(
        legacy_wire,
        PutOptions(
            kind="scientist.policy_request_frame",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.scientist.PolicyRequestFrame", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    legacy_frame = load_policy_request_frame(
        store,
        PolicyRequestFrameRef.model_validate(legacy_ref.model_dump(mode="python")),
    )
    rewritten_ref = persist_policy_request_frame(store, legacy_frame)

    legacy_bytes = store.get_bytes(legacy_ref)
    rewritten_bytes = store.get_bytes(rewritten_ref)
    assert rewritten_bytes == legacy_bytes, (
        json.loads(legacy_bytes),
        json.loads(rewritten_bytes),
    )
    assert rewritten_ref.artifact_id == legacy_ref.artifact_id

    legacy_implicit_wire = dict(legacy_wire)
    legacy_implicit_wire.pop("jurisdiction")
    implicit_ref = store.put_json(
        legacy_implicit_wire,
        PutOptions(
            kind="scientist.policy_request_frame",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.scientist.PolicyRequestFrame", version="1.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    implicit_frame = load_policy_request_frame(
        store,
        PolicyRequestFrameRef.model_validate(implicit_ref.model_dump(mode="python")),
    )
    rewritten_implicit_ref = persist_policy_request_frame(store, implicit_frame)

    implicit_bytes = store.get_bytes(implicit_ref)
    rewritten_implicit_bytes = store.get_bytes(rewritten_implicit_ref)
    assert rewritten_implicit_bytes == implicit_bytes, (
        json.loads(implicit_bytes),
        json.loads(rewritten_implicit_bytes),
    )
    assert rewritten_implicit_ref.artifact_id == implicit_ref.artifact_id

    with pytest.raises(ValueError, match="jurisdiction_origin_without_jurisdiction"):
        PolicyRequestFrame(
            schema_version="1.1",
            request_id="unknown-with-origin",
            policy_question="Q",
            jurisdiction_origin="jurisdiction",
        )


@pytest.mark.parametrize(
    ("frame_id", "candidate_id", "source_id", "expected_code"),
    [
        ("different-frame", "req-bound", "req-bound", "policy_request_frame_mismatch"),
        ("req-bound", "different-candidate", "req-bound", "policy_request_frame_mismatch"),
        ("req-bound", "req-bound", "different-source", "legal_source_pack_request_mismatch"),
    ],
    ids=["frame-candidate-mismatch", "candidate-frame-mismatch", "source-candidate-mismatch"],
)
def test_verify_source_pack_refuses_mismatched_request_ids_before_baseline_or_llm(
    monkeypatch: pytest.MonkeyPatch,
    frame_id: str,
    candidate_id: str,
    source_id: str,
    expected_code: str,
) -> None:
    def unexpected(*args, **kwargs):
        raise AssertionError("request binding mismatch must stop before verification")

    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._baseline_verified_claims",
        unexpected,
    )
    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._maybe_verify_with_llm",
        unexpected,
    )
    candidate_pack, source_pack, _quote = _policy_verified_candidate_fixture()
    candidate_pack = candidate_pack.model_copy(update={"request_id": candidate_id})
    source_pack = source_pack.model_copy(update={"request_id": source_id})
    frame = PolicyRequestFrame(
        request_id=frame_id,
        policy_question="Чи потрібна ліцензія?",
        jurisdiction="UA",
        jurisdiction_origin="jurisdiction",
    )

    report = verify_source_pack(
        None,
        ExperimentState(run_id="R_policy_verified_request_binding_red"),
        frame,
        candidate_pack,
        source_pack,
    )

    assert report.verification_cycles_completed == 0
    assert report.needs_expert_review
    assert report.unresolved_critical_gaps[0].category == expected_code
    assert "baseline_not_run" in report.notes
    assert "llm_verification_not_run" in report.notes


def test_verify_source_pack_rejects_source_jurisdiction_mismatch_before_baseline_or_llm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected(*args, **kwargs):
        raise AssertionError("source jurisdiction mismatch must stop verification")

    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._baseline_verified_claims",
        unexpected,
    )
    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._maybe_verify_with_llm",
        unexpected,
    )
    candidate_pack, source_pack, _quote = _policy_verified_candidate_fixture()
    frame = PolicyRequestFrame(
        request_id="req-bound",
        policy_question="Чи потрібна ліцензія?",
        jurisdiction="DE",
        jurisdiction_origin="jurisdiction",
    )

    report = verify_source_pack(
        None,
        ExperimentState(run_id="R_policy_verified_source_scope_red"),
        frame,
        candidate_pack,
        source_pack,
    )

    assert report.unresolved_critical_gaps[0].category == "legal_source_jurisdiction_mismatch"
    assert report.verification_cycles_completed == 0
    assert "baseline_not_run" in report.notes


def test_assemble_legal_candidate_pack_preserves_mixed_query_statuses(
    monkeypatch, tmp_path
) -> None:
    _, ctx, _ = _make_ctx(tmp_path, "R_policy_verified_mixed_retrieval")
    frame = PolicyRequestFrame(
        request_id="req-mixed-retrieval",
        policy_question="first retrieval query",
        jurisdiction="UA",
        jurisdiction_origin="jurisdiction",
        goals=["second retrieval query"],
    )
    state = ExperimentState(
        run_id="R_policy_verified_mixed_retrieval",
        params={"max_candidate_queries": 2},
    )

    class _MixedStatusToolkit:
        def assemble_legal_candidate_pack(
            self, query, *, jurisdiction="UA", domain=None, as_of=None
        ):
            del jurisdiction, domain, as_of
            if query == "first retrieval query":
                status = LegalRetrievalStatus(
                    query=query,
                    route="hybrid_facts",
                    search_mode="text",
                    vector_refusal_code="query_encoder_runtime_material_not_established",
                )
            else:
                status = LegalRetrievalStatus(
                    query=query,
                    route="provisions",
                    limitation_code="query_encoder_assets_unavailable",
                )
            return LegalCandidatePack(
                request_id="toolkit",
                queries=[query],
                legal_retrieval_status=[status],
            )

    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service._build_legal_toolkit",
        lambda ctx, state: _MixedStatusToolkit(),
    )
    pack = assemble_legal_candidate_pack(ctx, state, frame)

    assert [status.query for status in pack.legal_retrieval_status] == [
        "first retrieval query",
        "second retrieval query",
    ]
    assert pack.legal_retrieval_status[0].search_mode == "text"
    assert pack.legal_retrieval_status[0].vector_refusal_code == (
        "query_encoder_runtime_material_not_established"
    )
    assert pack.legal_retrieval_status[1].search_mode is None
    assert pack.legal_retrieval_status[1].limitation_code == "query_encoder_assets_unavailable"

    legacy_pack = LegalCandidatePack.model_validate(
        {"schema_version": "1.0", "request_id": "req-legacy"}
    )
    assert legacy_pack.schema_version == "1.0"
    assert legacy_pack.legal_retrieval_status == []


def _policy_verified_candidate_fixture(
    *,
    fact_updates: dict[str, object] | None = None,
) -> tuple[LegalCandidatePack, LegalSourcePack, str]:
    quote = "Ліцензія є обов'язковою для діяльності перевізника."
    fact = LegalFactResult(
        fact_id="fact-bound-1",
        subject_name="Держава",
        predicate="requires",
        object_name="ліцензія",
        fact_text=quote,
        confidence=0.99,
        norm_type="obligation",
        norm_type_canon="obligation",
        source_quote_uk=quote,
        trust_tier="normative_fact",
        grounding_status="exact_quote",
        doc_id="doc-1",
        version_id="v-1",
        doc_name="Mock transport law",
        doc_reestr_code="123",
        provision_anchor="art:1",
        provision_citation="стаття 1",
        jurisdiction="UA",
        similarity=1.0,
    )
    if fact_updates:
        fact = fact.model_copy(update=fact_updates)
    candidate_pack = LegalCandidatePack(request_id="req-bound", fact_hits=[fact])
    source_pack = LegalSourcePack(
        request_id="req-bound",
        source_bundles=[
            LegalSourceBundle(
                bundle_id="bundle-1",
                doc_id="doc-1",
                version_id="v-1",
                doc_name="Mock transport law",
                doc_reestr_code="123",
                source_family="law",
                primary_anchors=[
                    LegalSourceAnchor(
                        doc_id="doc-1",
                        version_id="v-1",
                        anchor="art:1",
                        citation_label="стаття 1",
                        provision_text=quote,
                    )
                ],
                candidate_fact_ids=[fact.fact_id],
            )
        ],
    )
    return candidate_pack, source_pack, quote


def test_exact_quote_binding_remains_unresolved_without_semantic_proof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service.create_traced_gateway_client",
        lambda **_kwargs: None,
    )
    candidate_pack, source_pack, _quote = _policy_verified_candidate_fixture()
    report = verify_source_pack(
        None,
        ExperimentState(
            run_id="R_policy_verified_exact_quote", params={"verification_cycles_completed": 91}
        ),
        PolicyRequestFrame(
            request_id="req-bound",
            policy_question="Чи потрібна ліцензія?",
            jurisdiction="UA",
            jurisdiction_origin="jurisdiction",
        ),
        candidate_pack,
        source_pack,
    )

    assert report.verification_cycles_completed == 1
    assert report.verified_claims == []
    assert report.verified_claim_citation_coverage_pct == 0.0
    assert report.needs_expert_review is True
    assert len(report.unresolved_critical_gaps) == 1
    assert report.unresolved_critical_gaps[0].category == ("semantic_relation_verification_missing")
    assert "semantic_relation_verification_not_established" in (
        report.unresolved_critical_gaps[0].description
    )


@pytest.mark.parametrize(
    ("fact_updates", "reason"),
    [
        ({"doc_id": "foreign-doc"}, "document_identity_mismatch"),
        ({"version_id": "v-old"}, "version_identity_mismatch"),
        ({"provision_anchor": ""}, "provision_anchor_missing"),
        ({"source_quote_uk": "Цього немає у вибраній нормі."}, "source_quote_not_exact_in_anchor"),
        ({"fact_text": "An English paraphrase."}, "claim_text_not_identical_to_source_quote"),
    ],
    ids=[
        "foreign-document",
        "foreign-version",
        "missing-provision",
        "foreign-quote",
        "paraphrase",
    ],
)
def test_baseline_source_binding_mismatches_stay_unresolved(
    monkeypatch: pytest.MonkeyPatch,
    fact_updates: dict[str, object],
    reason: str,
) -> None:
    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service.create_traced_gateway_client",
        lambda **_kwargs: None,
    )
    candidate_pack, source_pack, _quote = _policy_verified_candidate_fixture(
        fact_updates=fact_updates
    )
    report = verify_source_pack(
        None,
        ExperimentState(run_id="R_policy_verified_binding_mismatch"),
        PolicyRequestFrame(
            request_id="req-bound",
            policy_question="Чи потрібна ліцензія?",
            jurisdiction="UA",
            jurisdiction_origin="jurisdiction",
        ),
        candidate_pack,
        source_pack,
    )

    assert report.verified_claims == []
    assert report.needs_expert_review is True
    assert any(
        gap.category == "candidate_source_binding_unverified" and reason in gap.description
        for gap in report.unresolved_critical_gaps
    )


def test_llm_claims_remain_candidate_gaps_and_preserve_unresolved_gaps_and_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate_pack, source_pack, quote = _policy_verified_candidate_fixture()

    class _Client:
        async def generate(self, **_kwargs):
            return SimpleNamespace(
                content=json.dumps(
                    {
                        "claims": [
                            {
                                "anchor": "art:1",
                                "quote": quote,
                                "claim_text": "Модель пропонує непідтверджене твердження.",
                                "claim_type": "obligation",
                                "confidence": 0.99,
                            }
                        ],
                        "unresolved": [
                            {
                                "category": "llm_source_scope_unresolved",
                                "description": "The model reports an unresolved scope question.",
                            }
                        ],
                    },
                    ensure_ascii=False,
                )
            )

    monkeypatch.setattr(
        "polisyos.scientist.validation.policy_verified.service.create_traced_gateway_client",
        lambda **_kwargs: _Client(),
    )
    report = verify_source_pack(
        None,
        ExperimentState(run_id="R_policy_verified_llm_candidate"),
        PolicyRequestFrame(
            request_id="req-bound",
            policy_question="Чи потрібна ліцензія?",
            jurisdiction="UA",
            jurisdiction_origin="jurisdiction",
        ),
        candidate_pack,
        source_pack,
    )

    assert report.verified_claims == []
    assert report.verifier_calls_total == 1
    assert report.adjudicator_calls_total == 0
    assert report.verifier_disagreement_rate is None
    assert "verifier_disagreement_not_established" in report.notes
    assert report.needs_expert_review is True
    assert "llm_source_verification_candidate_only" in report.notes
    assert any(
        gap.category == "llm_claim_candidate_unverified"
        and gap.severity == "warning"
        and "Модель пропонує непідтверджене твердження." in gap.description
        for gap in report.unresolved_critical_gaps
    )
    assert any(
        gap.category == "semantic_relation_verification_missing"
        for gap in report.unresolved_critical_gaps
    )
    assert any(
        gap.category == "llm_source_scope_unresolved"
        and gap.description == "The model reports an unresolved scope question."
        for gap in report.unresolved_critical_gaps
    )

    frame = PolicyRequestFrame(
        request_id="req-bound",
        policy_question="Чи потрібна ліцензія?",
        jurisdiction="UA",
        jurisdiction_origin="jurisdiction",
    )
    option_set = draft_policy_option_set(
        ExperimentState(run_id="R_policy_verified_llm_candidate_options"),
        frame,
        report,
    )
    projected = build_verified_policy_report(
        ExperimentState(run_id="R_policy_verified_llm_candidate_projection"),
        frame,
        report,
        option_set,
    )

    assert option_set.verified_options == []
    assert [option.title for option in option_set.hypothesis_options] == ["Policy option draft"]
    assert projected.verified_legal_basis == []
    assert projected.executive_summary == (
        "Source review found 0 quote-attributed legal claims for 'Чи потрібна ліцензія?'. "
        "0 source-grounded option(s) and 1 draft option(s) needing legal evidence were prepared."
    )
    assert "Scientist verified" not in projected.executive_summary


def test_unverified_report_drafts_only_hypothesis_option() -> None:
    frame = PolicyRequestFrame(
        request_id="req-hypothesis",
        policy_question="Should licensing rules change?",
        jurisdiction="UA",
        jurisdiction_origin="jurisdiction",
    )
    gap = SourceCoverageGap(
        gap_id="gap-semantic-proof",
        category="semantic_relation_verification_missing",
        description="Independent legal claim-to-source semantic verification is unavailable.",
        severity="critical",
    )
    report = SourceVerificationReport(
        request_id=frame.request_id,
        unresolved_critical_gaps=[gap],
        needs_expert_review=True,
    )

    option_set = draft_policy_option_set(
        ExperimentState(run_id="R_policy_verified_hypothesis"),
        frame,
        report,
    )

    assert option_set.verified_options == []
    assert len(option_set.hypothesis_options) == 1
    assert option_set.hypothesis_options[0].hypothesis_basis is True


def test_verified_policy_report_projects_named_limits_and_full_basis() -> None:
    claims = [
        VerifiedLegalClaim(
            claim_id=f"claim-{index}",
            bundle_id="bundle-1",
            doc_id="doc-1",
            version_id="v-1",
            anchor=f"art:{index}",
            citation_label=f"стаття {index}",
            claim_type="obligation",
            claim_text=f"Requirement {index}",
            quote=f"Source quote {index}",
        )
        for index in range(31)
    ]
    gap = SourceCoverageGap(
        gap_id="gap-critical",
        category="semantic_relation_verification_missing",
        description="The source claim semantics remain unverified.",
        severity="critical",
        related_bundle_ids=["bundle-1"],
    )
    source_status = EvidenceSourceStatus(
        source=EvidenceSourceKind.LEGAL,
        configured=True,
        status=EvidenceSourceState.MISSING_PATH,
        path="/missing/legal.db",
        detail="legal-source-unavailable",
    )
    report = SourceVerificationReport(
        schema_version="1.0",
        verifier_disagreement_rate=0.0,
        request_id="req-projection",
        verified_claims=claims,
        unresolved_critical_gaps=[gap],
        needs_expert_review=True,
        source_statuses={EvidenceSourceKind.LEGAL.value: source_status},
    )
    option_set = PolicyOptionSet(
        request_id="req-projection",
        verified_options=[
            PolicyOption(
                option_id="option-1",
                title="Option",
                summary="Option summary",
                constraints=[f"constraint-{index}" for index in range(12)],
                thresholds=[f"threshold-{index}" for index in range(8)],
                timing=[f"timing-{index}" for index in range(8)],
                legal_basis_refs=["стаття 1"],
            )
        ],
    )

    projected = build_verified_policy_report(
        ExperimentState(run_id="R_policy_verified_projection"),
        PolicyRequestFrame(
            request_id="req-projection",
            policy_question="How should licensing change?",
            jurisdiction="UA",
            jurisdiction_origin="jurisdiction",
        ),
        report,
        option_set,
    )

    assert "0 quote-attributed legal claims" in projected.executive_summary
    assert "0 source-grounded option(s) and 1 draft option(s)" in projected.executive_summary
    # Historical formatting retains its limits. These values cannot be
    # reissued in a newly built report.
    findings, constraints, citations = _format_evidence_details(report, option_set)
    assert report.verified_claims == claims
    assert findings == [f"Requirement {index} [стаття {index}]" for index in range(30)]
    assert constraints == [
        *[f"constraint-{index}" for index in range(12)],
        *[f"threshold-{index}" for index in range(8)],
    ]
    assert citations == sorted(f"стаття {index} [doc-1:art:{index}]" for index in range(31))
    assert not projected.verified_legal_basis
    assert not projected.verified_findings
    assert not projected.constraints_and_timing
    assert not projected.citation_appendix
    assert projected.unresolved_critical_gaps == report.for_current_use().unresolved_critical_gaps
    assert len(projected.unresolved_critical_gaps) == 32
    assert projected.missing_evidence == [
        gap.description,
        *[f"Claim claim-{i} lacks verified support from doc-1 at art:{i}." for i in range(31)],
        "Evidence source 'legal' is unavailable (missing_path).",
    ]
    assert projected.source_statuses == report.source_statuses
    assert projected.needs_expert_review is True


def test_historical_quote_and_matching_link_cannot_count_as_current_support() -> None:
    report = SourceVerificationReport(
        request_id="req-old",
        schema_version="1.0",
        verified_claims=[
            VerifiedLegalClaim(
                claim_id="claim-old",
                bundle_id="bundle-1",
                doc_id="doc-1",
                version_id="v-1",
                anchor="art:1",
                citation_label="стаття 1",
                claim_type="obligation",
                claim_text="A license is required.",
                quote="Потрібна ліцензія.",
                supports_policy_option_ids=["verified_option_1"],
            )
        ],
    )
    option = PolicyOption(
        option_id="verified_option_1",
        title="Verified policy option",
        summary="Licensing",
        evidence_links=[PolicyEvidenceLink(option_id="verified_option_1", claim_id="claim-old")],
    )
    state = ExperimentState(run_id="R_historical_option")
    frame = PolicyRequestFrame(
        request_id=report.request_id,
        policy_question="Licensing",
        jurisdiction="UA",
        jurisdiction_origin="jurisdiction",
    )
    options = PolicyOptionSet(request_id=report.request_id, verified_options=[option])
    projected = build_verified_policy_report(state, frame, report, options)
    assert "0 quote-attributed legal claims" in projected.executive_summary
    assert "0 source-grounded option(s) and 1 draft option(s)" in projected.executive_summary
    assert report.verified_claims[0].quote == "Потрібна ліцензія."
    assert option.title == "Verified policy option"
    current = draft_policy_option_set(state, frame, report)
    assert not current.verified_options
    assert projected.policy_options == current.hypothesis_options
    assert projected.intervention_legal_basis_map == {"hypothesis_option_1": []}
    assert not projected.verified_legal_basis and not projected.citation_appendix
    assert not projected.verified_findings
    assert projected.needs_expert_review
    assert len(projected.unresolved_critical_gaps) == 1
    assert "Verified policy option" not in projected.model_dump_json()
    assert not report.unresolved_critical_gaps
    for bad_report, bad_options in [
        (report.model_copy(update={"request_id": "another"}), current),
        (report, current.model_copy(update={"request_id": "another"})),
    ]:
        with pytest.raises(ValueError, match="policy_report_request_mismatch"):
            build_verified_policy_report(state, frame, bad_report, bad_options)
    assert [draft.title for draft in current.hypothesis_options] == ["Policy option draft"]


def test_retry_cannot_downgrade_an_unresolved_critical_gap() -> None:
    from polisyos.scientist.validation.policy_verified.service import _merge_gaps

    critical = SourceCoverageGap(
        gap_id="same",
        category="semantic_relation_verification_missing",
        description="Unverified legal claim",
        severity="critical",
    )
    for weaker in (
        critical.model_copy(update={"severity": "warning"}),
        critical.model_copy(update={"resolved": True}),
    ):
        assert _merge_gaps([critical], [weaker]) == [critical]
        assert _merge_gaps([weaker], [critical]) == [critical]
