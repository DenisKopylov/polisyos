from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import (
    ArtifactBoundedManifestRead,
    CoreJsonReadBoundsRefusalError,
    CoreJsonReadLimits,
    SegmentedArtifactProfile,
)
from polisyos.core.artifacts.ids import ArtifactID
from polisyos.core.artifacts.manifest import ArtifactRef, InputRef
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.canon import CanonSpec, to_canonical_bytes
from polisyos.core.contracts.c4_persisted_profiles import c4_semantic_digest
from polisyos.scientist.evidence.claims.export import (
    ClaimExportAudience,
    ClaimLedgerExport,
    _format_resolved_claim_ledger,
)
from polisyos.scientist.evidence.claims.head_index import (
    CLAIM_LEDGER_AUTHORITY_PURPOSE,
    ArtifactStoreDecisionPacketRootRepository,
    ClaimBridgePendingProjection,
    ClaimDeliveryLease,
    ClaimLedgerHeadStatement,
    ClaimLedgerOwnerKey,
    ClaimLedgerOwnerKeyDerivationInput,
    FilesystemArtifactStoreClaimRootWalk,
    PersistedClaimLedgerHead,
    _RepositoryClaimLedgerOwner,
    derive_claim_ledger_owner_scope_ref,
)
from polisyos.scientist.evidence.claims.lifecycle import AppendOnlyClaimLedger
from polisyos.scientist.evidence.claims.models import (
    ClaimLedger,
    ClaimPublishability,
    ClaimRecord,
    ClaimSupportStatus,
    ClaimType,
)
from polisyos.scientist.methods.research_dag.models import (
    ResearchDAGArtifact,
    ResearchDAGEdge,
    ResearchDAGNode,
    ResearchEdgeType,
    ResearchNodeType,
)
from polisyos.scientist.methods.search.readiness import DecisionReadiness
from polisyos.scientist.orchestration.orchestrator.decision_card import DecisionCard
from polisyos.scientist.publishing.publisher import (
    DecisionGradeExport,
    OutputAudience,
    OutputOmissionRecord,
    apply_current_decision_grade_export,
    apply_current_decision_grade_export_async,
    assert_decision_grade_exports_consistent,
    compile_decision_grade_export,
    compile_decision_grade_exports,
    decision_grade_export_inputs,
    load_decision_grade_export,
    load_historical_decision_grade_export_metadata,
    persist_decision_grade_export,
)
from polisyos.scientist.validation.decision_validity import DecisionValidityService
from tests.unit.scientist.evidence.claims.test_head_index import (
    _fixture_policy,
    _FixtureIssuanceVerifier,
    _FixturePolicyResolver,
    _FixtureRootIssuer,
    _initialize_owner_from_ledger,
)

_TEST_READ_LIMITS = CoreJsonReadLimits(
    max_bytes=8 * 1024 * 1024,
    max_depth=64,
    max_elements=100_000,
    max_manifest_bytes=1_000_000,
)


def _ref(seed: str, *, kind: str = "scientist.test") -> ArtifactRef:
    return ArtifactRef(
        artifact_id=ArtifactID.model_validate(
            "sha256:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()
        ),
        kind=kind,
        media_type="application/json",
    )


def _claim(
    claim_id: str,
    *,
    publishability: ClaimPublishability,
) -> ClaimRecord:
    blocked = publishability is ClaimPublishability.BLOCKED
    return ClaimRecord(
        claim_id=claim_id,
        run_id="run_compiler",
        claim_type=ClaimType.FACTUAL,
        text=f"{claim_id} decision claim.",
        support_status=ClaimSupportStatus.CONTESTED if blocked else ClaimSupportStatus.SUPPORTED,
        publishability=publishability,
        readiness_level=DecisionReadiness.ANALYST_ADVISORY,
        evidence_refs=[_ref(f"{claim_id}-evidence", kind="scientist.source_snippet")],
        counterevidence_refs=[_ref(f"{claim_id}-counter", kind="scientist.source_snippet")]
        if blocked
        else [],
        blocked_reasons=["counterevidence unresolved"] if blocked else [],
        source_attribution=["source A"] if not blocked else [],
    )


def _ledger() -> AppendOnlyClaimLedger:
    return AppendOnlyClaimLedger(
        run_id="run_compiler",
        current_claims=[
            _claim("claim_public", publishability=ClaimPublishability.PUBLISHABLE),
            _claim("claim_blocked", publishability=ClaimPublishability.BLOCKED),
        ],
    )


@dataclass(frozen=True, slots=True)
class _StableClaimOwner:
    ledger: AppendOnlyClaimLedger
    head: PersistedClaimLedgerHead
    pending_projection: ClaimBridgePendingProjection

    def resolve_current(self, *, owner_key: ClaimLedgerOwnerKey) -> PersistedClaimLedgerHead:
        assert owner_key == self.head.statement.owner_key
        return self.head

    def export_current(
        self,
        *,
        owner_key: ClaimLedgerOwnerKey,
        audience: ClaimExportAudience,
    ) -> ClaimLedgerExport:
        assert owner_key == self.head.statement.owner_key
        return _format_resolved_claim_ledger(
            self.ledger,
            audience=audience,
            pending_projection=self.pending_projection,
        )


def _stable_owner(
    ledger: AppendOnlyClaimLedger,
    claims_ref: ArtifactRef,
    *,
    pending_projection: ClaimBridgePendingProjection | None = None,
) -> tuple[_StableClaimOwner, ClaimLedgerOwnerKey]:
    derivation = ClaimLedgerOwnerKeyDerivationInput(
        base_claims_ref=claims_ref,
        base_claims_content_hash=str(claims_ref.artifact_id),
        requested_authority_purpose=CLAIM_LEDGER_AUTHORITY_PURPOSE,
    )
    owner_key = ClaimLedgerOwnerKey(
        scope_ref=derive_claim_ledger_owner_scope_ref(derivation),
        claim_owner_ref="fixture-decision-grade-owner",
        authority_purpose=CLAIM_LEDGER_AUTHORITY_PURPOSE,
        derivation_input=derivation,
    )
    statement = ClaimLedgerHeadStatement(
        root_identity=str(_ref("root-identity").artifact_id),
        root_receipt_ref=_ref("root", kind="scientist.claims.ledger_root"),
        root_receipt_content_hash=str(_ref("root-content").artifact_id),
        owner_key=owner_key,
        ledger_artifact_ref=claims_ref,
        ledger_raw_cas_hash=str(claims_ref.artifact_id),
        generation=0,
        predecessor_head_ref=None,
        bridge_result_refs=(),
        issuance_verifier_receipt_ref=_ref(
            "issuance-verifier",
            kind="scientist.claims.ledger_root_verification",
        ),
        issuance_verifier_receipt_content_hash=str(_ref("issuance-verifier-content").artifact_id),
    )
    head = PersistedClaimLedgerHead(
        head_ref=_ref("head", kind="scientist.claims.ledger_head"),
        head_content_hash=c4_semantic_digest("claim_ledger_head", statement),
        statement=statement,
    )
    return _StableClaimOwner(
        ledger=ledger,
        head=head,
        pending_projection=pending_projection
        or ClaimBridgePendingProjection(completed_batch_denominator_established=True),
    ), owner_key


def _repository_owner(tmp_path, ledger: AppendOnlyClaimLedger):
    store = FileSystemCAS(tmp_path / "cas")
    policy = _fixture_policy(store)
    owner = _RepositoryClaimLedgerOwner(
        store=store,
        policy_resolver=_FixturePolicyResolver(policy),
        root_issuer=_FixtureRootIssuer(store),
        issuance_verifier=_FixtureIssuanceVerifier(store),
        head_index_root=tmp_path / "heads",
        decision_packets=ArtifactStoreDecisionPacketRootRepository(
            store=store,
            verifier_provenance_ref=policy.verifier_provenance_ref,
        ),
        independent_walk=FilesystemArtifactStoreClaimRootWalk(
            store=store,
            artifact_root=store.root,
        ),
        completed_batches=DecisionValidityService(store),
    )
    prepared, _, _ = _initialize_owner_from_ledger(
        owner=owner,
        store=store,
        ledger=ClaimLedger(run_id=ledger.run_id, claims=list(ledger.current_claims)),
    )
    return store, owner, prepared.owner_key, prepared.initial_ledger_ref


def _legacy_ledger_without_dag_ref() -> AppendOnlyClaimLedger:
    return AppendOnlyClaimLedger(
        run_id="run_legacy_dag",
        current_claims=[
            ClaimRecord(
                claim_id="claim_public",
                run_id="run_legacy_dag",
                claim_type=ClaimType.FACTUAL,
                text="Legacy DAG-compatible claim.",
                support_status=ClaimSupportStatus.SUPPORTED,
                publishability=ClaimPublishability.PUBLISHABLE,
                readiness_level=DecisionReadiness.ANALYST_ADVISORY,
                evidence_refs=[_ref("legacy-evidence")],
            )
        ],
    )


def _dag() -> ResearchDAGArtifact:
    source_ref = _ref("source", kind="scientist.source")
    return ResearchDAGArtifact(
        run_id="run_compiler",
        workflow_id="scientist_policy_design",
        created_at=datetime(2026, 4, 28, tzinfo=UTC),
        claim_ledger_ref=_ref("claims", kind="scientist.claim_ledger_v2"),
        nodes=[
            ResearchDAGNode(
                node_id="question",
                node_type=ResearchNodeType.QUESTION,
                run_id="run_compiler",
                workflow_id="scientist_policy_design",
                producer="planner",
                summary="Normalize policy question.",
            ),
            ResearchDAGNode(
                node_id="source",
                node_type=ResearchNodeType.SOURCE_READ,
                run_id="run_compiler",
                workflow_id="scientist_policy_design",
                producer="safe_fetch",
                summary="Read public source.",
                artifact_refs=[source_ref],
                output_fingerprint="source-fingerprint",
            ),
            ResearchDAGNode(
                node_id="synthesis",
                node_type=ResearchNodeType.SYNTHESIS,
                run_id="run_compiler",
                workflow_id="scientist_policy_design",
                producer="compiler",
                summary="Synthesize approved claim.",
                claim_ids=["claim_public", "claim_blocked"],
            ),
        ],
        edges=[
            ResearchDAGEdge(
                source_node_id="question",
                target_node_id="source",
                edge_type=ResearchEdgeType.DEPENDS_ON,
            ),
            ResearchDAGEdge(
                source_node_id="source",
                target_node_id="synthesis",
                edge_type=ResearchEdgeType.SUPPORTS,
                claim_ids=["claim_public"],
            ),
        ],
    )


def _legacy_dag_without_claim_ref() -> ResearchDAGArtifact:
    return ResearchDAGArtifact(
        run_id="run_legacy_dag",
        workflow_id="scientist_policy_design",
        created_at=datetime(2026, 4, 28, tzinfo=UTC),
        nodes=[
            ResearchDAGNode(
                node_id="question",
                node_type=ResearchNodeType.QUESTION,
                run_id="run_legacy_dag",
                workflow_id="scientist_policy_design",
                producer="planner",
                summary="Normalize legacy DAG question.",
            )
        ],
    )


def test_compiles_four_audience_tiers_from_same_claim_ledger_and_dag() -> None:
    claims_ref = _ref("claims", kind="scientist.claim_ledger_v2")
    dag_ref = _ref("dag", kind="scientist.research_dag")
    claim_owner, owner_key = _stable_owner(_ledger(), claims_ref)

    exports = compile_decision_grade_exports(
        run_id="run_compiler",
        research_dag_ref=dag_ref,
        claim_owner=claim_owner,
        claim_owner_key=owner_key,
        research_dag=_dag(),
        decision_payload={"policy_summary": "Approved claim summary."},
    )

    assert set(exports) == set(OutputAudience)
    assert_decision_grade_exports_consistent(exports.values())
    public = exports[OutputAudience.PUBLIC]
    reviewer = exports[OutputAudience.REVIEWER]
    expert = exports[OutputAudience.EXPERT]
    machine = exports[OutputAudience.MACHINE]

    assert public.payload["approved_claims"][0]["claim_id"] == "claim_public"
    current_head = public.payload["claim_current_head"]
    assert current_head["head_ref"]["artifact_id"] == str(claim_owner.head.head_ref.artifact_id)
    assert current_head["ledger_artifact_ref"]["artifact_id"] == str(claims_ref.artifact_id)
    assert current_head["predicate_class"] == "independently_reconciled"
    forged = public.model_dump(mode="json")
    forged["payload"]["claim_current_head"]["head_content_hash"] = str(
        _ref("forged-current-head").artifact_id
    )
    with pytest.raises(
        ValidationError,
        match="decision-grade claim current-head trust mismatch",
    ):
        DecisionGradeExport.model_validate(forged)
    assert public.payload["blocked_claim_summary"]["blocked_claims_omitted"] is True
    assert public.omissions
    assert (
        reviewer.payload["blocked_claim_summary"]["blocked_claims"][0]["claim_id"]
        == "claim_blocked"
    )
    assert expert.payload["methods"]["workflow_id"] == "scientist_policy_design"
    assert machine.payload["frontend_trust_view"]["claims_ref"]["artifact_id"] == str(
        claims_ref.artifact_id
    )
    assert machine.payload["frontend_trust_view"]["research_step_count"] == 3


def test_compiled_card_keeps_stale_validity_limited_with_zero_claim_blockers() -> None:
    claims_ref = _ref("claims", kind="scientist.claim_ledger_v2")
    dag_ref = _ref("dag", kind="scientist.research_dag")
    ledger = AppendOnlyClaimLedger(
        run_id="run_compiler",
        current_claims=[_claim("claim_public", publishability=ClaimPublishability.PUBLISHABLE)],
    )
    claim_owner, owner_key = _stable_owner(ledger, claims_ref)
    common = {
        "run_id": "run_compiler",
        "research_dag_ref": dag_ref,
        "claim_owner": claim_owner,
        "claim_owner_key": owner_key,
        "research_dag": _dag(),
    }
    report = {
        "schema_version": "1.0",
        "decision_packet_ref": _ref("decision-packet").model_dump(mode="json"),
    }
    valid_exports = compile_decision_grade_exports(
        **common,
        continuous_governance_report={**report, "status": "valid"},
    )
    stale_exports = compile_decision_grade_exports(
        **common,
        continuous_governance_report={**report, "status": "stale"},
    )

    valid_card = DecisionCard.from_decision_grade_export(valid_exports[OutputAudience.PUBLIC])
    stale_card = DecisionCard.from_decision_grade_export(stale_exports[OutputAudience.PUBLIC])

    assert valid_card.issues.blocker_count == stale_card.issues.blocker_count == 0
    assert valid_card.verdict.value == "APPROVE", (
        valid_card.decision_suitability,
        valid_card.decision_status,
        valid_card.decision_warnings,
    )
    assert stale_card.verdict.value == "REVIEW"
    assert stale_card.decision_status == "stale"
    assert stale_card.decision_suitability == "limited"


def test_audience_bundle_rejects_status_and_claim_projection_drift() -> None:
    claims_ref = _ref("claims", kind="scientist.claim_ledger_v2")
    dag_ref = _ref("dag", kind="scientist.research_dag")
    claim_owner, owner_key = _stable_owner(_ledger(), claims_ref)
    exports = compile_decision_grade_exports(
        run_id="run_compiler",
        research_dag_ref=dag_ref,
        claim_owner=claim_owner,
        claim_owner_key=owner_key,
        research_dag=_dag(),
    )
    with pytest.raises(ValueError, match="include every output audience"):
        assert_decision_grade_exports_consistent(list(exports.values())[:-1])
    with pytest.raises(ValueError, match="one output per audience"):
        assert_decision_grade_exports_consistent(
            [*exports.values(), exports[OutputAudience.PUBLIC]]
        )
    reviewer = exports[OutputAudience.REVIEWER]

    payload_audience_drift = reviewer.model_dump(mode="json")
    payload_audience_drift["payload"]["audience"] = OutputAudience.EXPERT.value
    mismatched_audience_reviewer = DecisionGradeExport.model_validate(payload_audience_drift)
    with pytest.raises(ValueError, match="audience binding mismatch"):
        assert_decision_grade_exports_consistent(
            [
                exports[OutputAudience.PUBLIC],
                mismatched_audience_reviewer,
                exports[OutputAudience.EXPERT],
                exports[OutputAudience.MACHINE],
            ]
        )

    mismatched_status = reviewer.model_dump(mode="json")
    mismatched_status["payload"]["continuous_governance"]["status"] = "stale"
    with pytest.raises(ValidationError, match="decision_grade_export_validity_status_mismatch"):
        DecisionGradeExport.model_validate(mismatched_status)

    stale_payload = reviewer.model_dump(mode="json")
    stale_payload["payload"]["continuous_governance"]["status"] = "stale"
    stale_payload["payload"]["trust_provenance"]["continuous_governance_status"] = "stale"
    stale_reviewer = DecisionGradeExport.model_validate(stale_payload)
    with pytest.raises(ValueError, match="one current validity status"):
        assert_decision_grade_exports_consistent(
            [
                exports[OutputAudience.PUBLIC],
                stale_reviewer,
                exports[OutputAudience.EXPERT],
                exports[OutputAudience.MACHINE],
            ]
        )

    changed_claim_payload = reviewer.model_dump(mode="json")
    changed_claim_payload["payload"]["claim_ledger_export"]["claims"][0]["support_status"] = (
        "weakly_supported"
    )
    changed_claim_reviewer = DecisionGradeExport.model_validate(changed_claim_payload)
    with pytest.raises(ValueError, match="disagree on claim projections"):
        assert_decision_grade_exports_consistent(
            [
                exports[OutputAudience.PUBLIC],
                changed_claim_reviewer,
                exports[OutputAudience.EXPERT],
                exports[OutputAudience.MACHINE],
            ]
        )

    changed_source_payload = reviewer.model_dump(mode="json")
    changed_source_payload["payload"]["claim_ledger_export"]["claims"][0]["source_attribution"] = [
        "different source"
    ]
    changed_source_reviewer = DecisionGradeExport.model_validate(changed_source_payload)
    with pytest.raises(ValueError, match="disagree on claim projections"):
        assert_decision_grade_exports_consistent(
            [
                exports[OutputAudience.PUBLIC],
                changed_source_reviewer,
                exports[OutputAudience.EXPERT],
                exports[OutputAudience.MACHINE],
            ]
        )


@pytest.mark.parametrize(
    "owner_text",
    [
        "Owner-admitted government balance is 602.5.",
        "Owner-admitted annual inflation rate is 0.04.",
    ],
    ids=["same-value", "unrelated-claim"],
)
def test_public_summary_uses_owner_claim_over_unbound_candidate_text(owner_text: str) -> None:
    claims_ref = _ref("claims", kind="scientist.claim_ledger_v2")
    dag_ref = _ref("dag", kind="scientist.research_dag")
    owner_claim = _claim(
        "claim_public",
        publishability=ClaimPublishability.PUBLISHABLE,
    ).model_copy(update={"text": owner_text})
    internal_claim = ClaimRecord(
        claim_id="claim_internal",
        run_id="run_compiler",
        claim_type=ClaimType.FACTUAL,
        text="Internal working estimate.",
        support_status=ClaimSupportStatus.SUPPORTED,
        publishability=ClaimPublishability.INTERNAL_ONLY,
        readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
    )
    ledger = AppendOnlyClaimLedger(
        run_id="run_compiler",
        current_claims=[owner_claim, internal_claim],
    )
    claim_owner, owner_key = _stable_owner(ledger, claims_ref)
    candidate_summary = "Candidate-only N5 government.balance is 602.5."

    exports = compile_decision_grade_exports(
        run_id="run_compiler",
        research_dag_ref=dag_ref,
        claim_owner=claim_owner,
        claim_owner_key=owner_key,
        research_dag=_dag(),
        decision_payload={
            "policy_summary": candidate_summary,
            "n5_result_ref": "sha256:5a6b5364ebe317afe2127b1a496d5117a7a54f4188b9352de2088860c01c5566",
            "authority_purpose": "cycle_input_candidate_only",
            "currentness_status": "not_established",
            "publication_authority": False,
            "uncertainty": {"limits": ["expert caller uncertainty remains available"]},
        },
    )

    public = exports[OutputAudience.PUBLIC]
    expert = exports[OutputAudience.EXPERT]
    assert public.payload["summary"] == owner_claim.text
    assert public.payload["claim_ledger_summary"]["publishability_counts"] == {
        "internal_only": 1,
        "publishable": 1,
    }
    assert internal_claim.text not in str(public.payload)
    assert public.payload["summary"] != candidate_summary
    assert public.payload["approved_claims"] == [
        {
            "claim_id": owner_claim.claim_id,
            "text": owner_claim.text,
            "claim_type": owner_claim.claim_type.value,
            "support_status": owner_claim.support_status.value,
            "publishability": owner_claim.publishability.value,
            "readiness_level": owner_claim.readiness_level.value,
            "source_attribution": owner_claim.source_attribution,
        }
    ]
    assert public.claims_ref == claims_ref
    assert public.payload["trust_provenance"]["claims_ref"]["artifact_id"] == str(
        claims_ref.artifact_id
    )
    assert public.payload["limits"]["claim_currentness"] == "current"
    assert public.payload["limits"]["claim_count"] == 2
    assert public.payload["limits"]["publication_ready"] is True
    assert expert.payload["uncertainty"] == {
        "limits": ["expert caller uncertainty remains available"]
    }
    assert expert.payload["assumptions"] == {
        "items": ["expert caller uncertainty remains available"],
        "count": 1,
    }


def test_public_summary_withholds_free_text_when_claim_currentness_is_unestablished() -> None:
    claims_ref = _ref("claims", kind="scientist.claim_ledger_v2")
    dag_ref = _ref("dag", kind="scientist.research_dag")
    ledger = AppendOnlyClaimLedger(
        run_id="run_compiler",
        current_claims=[_claim("claim_public", publishability=ClaimPublishability.PUBLISHABLE)],
    )
    claim_owner, owner_key = _stable_owner(
        ledger,
        claims_ref,
        pending_projection=ClaimBridgePendingProjection(
            completed_batch_denominator_established=False,
            unresolved_mapping=True,
        ),
    )

    export = compile_decision_grade_export(
        run_id="run_compiler",
        audience=OutputAudience.PUBLIC,
        research_dag_ref=dag_ref,
        claim_owner=claim_owner,
        claim_owner_key=owner_key,
        research_dag=_dag(),
        decision_payload={"policy_summary": "Candidate-only N5 government.balance is 602.5."},
    )

    assert export.payload["summary"] == (
        "Public claim summary withheld while Claim Ledger currentness is not established."
    )
    assert export.payload["limits"]["claim_currentness"] == "not_established"
    assert export.payload["limits"]["publication_ready"] is False
    assert export.payload["approved_claims"] == []


def test_public_summary_withholds_caller_text_when_owner_has_only_a_draft() -> None:
    claims_ref = _ref("claims", kind="scientist.claim_ledger_v2")
    dag_ref = _ref("dag", kind="scientist.research_dag")
    draft_claim = _claim(
        "claim_draft",
        publishability=ClaimPublishability.DRAFT,
    )
    ledger = AppendOnlyClaimLedger(
        run_id="run_compiler",
        current_claims=[draft_claim],
    )
    claim_owner, owner_key = _stable_owner(ledger, claims_ref)

    export = compile_decision_grade_export(
        run_id="run_compiler",
        audience=OutputAudience.PUBLIC,
        research_dag_ref=dag_ref,
        claim_owner=claim_owner,
        claim_owner_key=owner_key,
        research_dag=_dag(),
        decision_payload={"policy_summary": "Candidate-only N5 government.balance is 602.5."},
    )

    assert export.payload["summary"] == (
        "Public claim summary withheld because owner-qualified claims are limited."
    )
    assert export.payload["approved_claims"] == []
    assert export.payload["limits"]["claim_currentness"] == "current"
    assert export.payload["limits"]["claim_count"] == 1
    assert export.payload["limits"]["publication_ready"] is False
    assert export.omissions


def test_publication_readiness_rejects_a_claim_with_unresolved_source() -> None:
    claims_ref = _ref("claims", kind="scientist.claim_ledger_v2")
    dag_ref = _ref("dag", kind="scientist.research_dag")
    missing_source = ClaimRecord(
        claim_id="claim_missing_source",
        run_id="run_compiler",
        claim_type=ClaimType.CAUSAL,
        text="The policy increased use.",
        support_status=ClaimSupportStatus.NOT_EVALUABLE,
        publishability=ClaimPublishability.REVIEW_REQUIRED,
        readiness_level=DecisionReadiness.RESEARCH_ARTIFACT,
        blocked_reasons=["claim_evidence_not_resolved"],
    )
    ledger = AppendOnlyClaimLedger(
        run_id="run_compiler",
        current_claims=[missing_source],
    )
    claim_owner, owner_key = _stable_owner(ledger, claims_ref)
    export = compile_decision_grade_export(
        run_id="run_compiler",
        audience=OutputAudience.PUBLIC,
        research_dag_ref=dag_ref,
        claim_owner=claim_owner,
        claim_owner_key=owner_key,
        research_dag=_dag(),
    )

    assert export.payload["claim_ledger_summary"]["publishability_counts"]["review_required"] == 1
    assert export.payload["claim_ledger_summary"]["publication_ready"] is False
    assert export.payload["approved_claims"] == []


def test_public_summary_withholds_caller_text_when_owner_has_no_claims() -> None:
    claims_ref = _ref("claims", kind="scientist.claim_ledger_v2")
    dag_ref = _ref("dag", kind="scientist.research_dag")
    ledger = AppendOnlyClaimLedger(run_id="run_compiler", current_claims=[])
    claim_owner, owner_key = _stable_owner(ledger, claims_ref)

    export = compile_decision_grade_export(
        run_id="run_compiler",
        audience=OutputAudience.PUBLIC,
        research_dag_ref=dag_ref,
        claim_owner=claim_owner,
        claim_owner_key=owner_key,
        research_dag=_dag(),
        decision_payload={"policy_summary": "Candidate-only N5 government.balance is 602.5."},
    )

    assert export.payload["summary"] == (
        "Public claim summary withheld because no owner-qualified public claims are available."
    )
    assert export.payload["claim_ledger_summary"]["publication_ready"] is False
    assert export.payload["limits"]["publication_ready"] is False
    assert export.payload["approved_claims"] == []
    assert export.payload["limits"]["claim_currentness"] == "current"
    assert export.payload["limits"]["claim_count"] == 0
    assert export.omissions == []


def test_decision_grade_export_persists_with_claim_and_dag_lineage(tmp_path) -> None:
    store, claim_owner, owner_key, claims_ref = _repository_owner(tmp_path, _ledger())
    dag_ref = _ref("dag", kind="scientist.research_dag")
    dag = _dag().model_copy(update={"claim_ledger_ref": claims_ref})
    export = compile_decision_grade_export(
        run_id="run_compiler",
        audience=OutputAudience.MACHINE,
        research_dag_ref=dag_ref,
        claim_owner=claim_owner,
        claim_owner_key=owner_key,
        research_dag=dag,
    )

    inputs = decision_grade_export_inputs(export)
    assert [item.role for item in inputs] == ["claims", "research_dag"]

    export_ref = persist_decision_grade_export(
        store,
        export,
        claim_owner=claim_owner,
        claim_owner_key=owner_key,
    )

    assert export_ref.kind == "scientist.decision_grade_export"
    assert (
        apply_current_decision_grade_export(
            store,
            export_ref,
            audience=OutputAudience.MACHINE,
            claim_owner=claim_owner,
            claim_owner_key=owner_key,
            read_limits=_TEST_READ_LIMITS,
            apply=lambda selected, _head, _claims: selected,
        )
        == export
    )
    with pytest.raises(CoreJsonReadBoundsRefusalError):
        apply_current_decision_grade_export(
            store,
            export_ref,
            audience=OutputAudience.MACHINE,
            claim_owner=claim_owner,
            claim_owner_key=owner_key,
            read_limits=CoreJsonReadLimits(
                max_bytes=1,
                max_depth=64,
                max_elements=100_000,
                max_manifest_bytes=1_000_000,
            ),
            apply=lambda selected, _head, _claims: selected,
        )

    substituted = export.model_copy(
        update={
            "payload": {
                **export.payload,
                "claim_ledger_export": {
                    **export.payload["claim_ledger_export"],
                    "claims": [],
                },
            }
        }
    )
    with pytest.raises(ValueError, match="claim_owner_projection_mismatch"):
        persist_decision_grade_export(
            store,
            substituted,
            claim_owner=claim_owner,
            claim_owner_key=owner_key,
        )


def test_unappointed_or_mismatched_owner_cannot_persist_decision_grade_export(
    tmp_path, monkeypatch
) -> None:
    store, owner, owner_key, claims_ref = _repository_owner(tmp_path, _ledger())
    export = compile_decision_grade_export(
        run_id="run_compiler",
        audience=OutputAudience.MACHINE,
        research_dag_ref=_ref("dag", kind="scientist.research_dag"),
        claim_owner=owner,
        claim_owner_key=owner_key,
        research_dag=_dag().model_copy(update={"claim_ledger_ref": claims_ref}),
    )
    unappointed, unappointed_key = _stable_owner(_ledger(), claims_ref)
    other_store = FileSystemCAS(tmp_path / "other-cas")
    writes: list[object] = []
    original_put_json = other_store.put_json

    def observe_put_json(*args, **kwargs):
        writes.append(args[0])
        return original_put_json(*args, **kwargs)

    monkeypatch.setattr(other_store, "put_json", observe_put_json)
    with pytest.raises(ValueError, match="claim_owner_fence_not_established"):
        persist_decision_grade_export(
            other_store,
            export,
            claim_owner=unappointed,
            claim_owner_key=unappointed_key,
        )
    with pytest.raises(ValueError, match="claim_owner_store_mismatch"):
        persist_decision_grade_export(
            other_store,
            export,
            claim_owner=owner,
            claim_owner_key=owner_key,
        )
    assert writes == []


def test_segmented_export_round_trip_and_history_view_hide_claim_payload(tmp_path) -> None:
    store, owner, owner_key, claims_ref = _repository_owner(tmp_path, _ledger())
    export = compile_decision_grade_export(
        run_id="run_compiler",
        audience=OutputAudience.MACHINE,
        research_dag_ref=_ref("dag", kind="scientist.research_dag"),
        claim_owner=owner,
        claim_owner_key=owner_key,
        research_dag=_dag().model_copy(update={"claim_ledger_ref": claims_ref}),
    )
    profile = SegmentedArtifactProfile(
        max_segment_bytes=512,
        max_node_bytes=4096,
        max_manifest_bytes=1_000_000,
        fanout=4,
        max_depth=8,
    )

    ref = persist_decision_grade_export(
        store,
        export,
        claim_owner=owner,
        claim_owner_key=owner_key,
        segmented_profile=profile,
    )

    assert store.get_manifest(ref).artifact_schema.name == "polisyos.core.segmented_artifact.root"
    current = apply_current_decision_grade_export(
        store,
        ref,
        audience=OutputAudience.MACHINE,
        claim_owner=owner,
        claim_owner_key=owner_key,
        read_limits=_TEST_READ_LIMITS,
        segmented_profile=profile,
        apply=lambda selected, _head, _claims: selected,
    )
    assert current == export
    history = load_historical_decision_grade_export_metadata(
        store,
        ref,
        read_limits=_TEST_READ_LIMITS,
        segmented_profile=profile,
    )
    assert history.run_id == export.run_id
    assert history.audience is OutputAudience.MACHINE
    assert history.claim_currentness == "not_established"
    assert "claim_ledger_export" not in history.model_dump()
    with pytest.raises(ValueError, match="claim_owner_required"):
        load_decision_grade_export(store, ref)


@pytest.mark.asyncio
async def test_async_current_export_keeps_owner_fence_through_consumer_callback(
    tmp_path, monkeypatch
) -> None:
    store, owner, owner_key, claims_ref = _repository_owner(tmp_path, _ledger())
    export = compile_decision_grade_export(
        run_id="run_compiler",
        audience=OutputAudience.MACHINE,
        research_dag_ref=_ref("dag", kind="scientist.research_dag"),
        claim_owner=owner,
        claim_owner_key=owner_key,
        research_dag=_dag().model_copy(update={"claim_ledger_ref": claims_ref}),
    )
    ref = persist_decision_grade_export(
        store,
        export,
        claim_owner=owner,
        claim_owner_key=owner_key,
    )
    loop_thread = threading.get_ident()
    read_threads: list[int] = []
    original_bounded_manifest = store.read_raw_manifest_bytes_bounded

    def tracked_bounded_manifest(
        selected_ref: ArtifactRef | ArtifactID | str, **kwargs
    ) -> ArtifactBoundedManifestRead:
        receipt = original_bounded_manifest(selected_ref, **kwargs)
        if selected_ref == ref:
            assert kwargs["max_manifest_bytes"] == _TEST_READ_LIMITS.max_manifest_bytes
            read_threads.append(threading.get_ident())
        return receipt

    monkeypatch.setattr(store, "read_raw_manifest_bytes_bounded", tracked_bounded_manifest)

    async def consume(
        selected_export: DecisionGradeExport,
        _head: PersistedClaimLedgerHead,
        _claim_export: ClaimLedgerExport,
        lease: ClaimDeliveryLease,
    ) -> str:
        assert threading.get_ident() == loop_thread
        assert await lease.checkpoint() > 0
        return selected_export.run_id

    result = await apply_current_decision_grade_export_async(
        store,
        ref,
        audience=OutputAudience.MACHINE,
        claim_owner=owner,
        claim_owner_key=owner_key,
        read_limits=_TEST_READ_LIMITS,
        timeout_seconds=10,
        apply=consume,
    )

    assert result == "run_compiler"
    assert read_threads
    assert all(thread_id != loop_thread for thread_id in read_threads)


def test_decision_grade_export_binds_selected_view_in_lineage_and_trust(tmp_path) -> None:
    store, claim_owner, owner_key, claims_ref = _repository_owner(tmp_path, _ledger())
    claims_profile = claims_ref.manifest_profile_sha256
    assert claims_profile is not None
    dag_profile = "sha256:" + "b" * 64
    dag_ref = _ref("dag", kind="scientist.research_dag").model_copy(
        update={"manifest_profile_sha256": dag_profile}
    )
    dag = _dag().model_copy(update={"claim_ledger_ref": claims_ref})

    export = compile_decision_grade_export(
        run_id="run_compiler",
        audience=OutputAudience.MACHINE,
        research_dag_ref=dag_ref,
        claim_owner=claim_owner,
        claim_owner_key=owner_key,
        research_dag=dag,
    )

    assert decision_grade_export_inputs(export) == [
        InputRef(
            artifact_id=claims_ref.artifact_id,
            role="claims",
            manifest_profile_sha256=claims_profile,
        ),
        InputRef(
            artifact_id=dag_ref.artifact_id,
            role="research_dag",
            manifest_profile_sha256=dag_profile,
        ),
    ]
    trust = export.payload["trust_provenance"]
    assert trust["claims_ref"]["manifest_profile_sha256"] == claims_profile
    assert trust["research_dag_ref"]["manifest_profile_sha256"] == dag_profile
    assert export.schema_version == "1.1"
    assert export.payload["schema_version"] == "1.1"
    assert export.payload["trust_provenance"]["schema_version"] == "1.1"

    for nested_schema in ("payload", "trust_provenance"):
        forged = export.model_dump(mode="json")
        nested = forged["payload"]
        if nested_schema == "trust_provenance":
            nested = nested["trust_provenance"]
        nested["schema_version"] = "1.0"
        with pytest.raises(ValidationError, match="schema_version_mismatch"):
            DecisionGradeExport.model_validate(forged)

    for replacement_profile in (None, "sha256:" + "c" * 64):
        forged = export.model_dump(mode="json")
        claims_payload = forged["payload"]["trust_provenance"]["claims_ref"]
        if replacement_profile is None:
            claims_payload.pop("manifest_profile_sha256")
        else:
            claims_payload["manifest_profile_sha256"] = replacement_profile
        with pytest.raises(ValidationError, match="claims_ref does not match"):
            DecisionGradeExport.model_validate(forged)

    forged_export = export.model_copy(
        update={
            "payload": {
                **export.payload,
                "trust_provenance": {
                    **export.payload["trust_provenance"],
                    "claims_ref": {
                        "artifact_id": str(claims_ref.artifact_id),
                        "kind": claims_ref.kind,
                        "media_type": claims_ref.media_type,
                    },
                },
            }
        }
    )
    with pytest.raises(ValidationError, match="claims_ref does not match"):
        persist_decision_grade_export(
            store,
            forged_export,
            claim_owner=claim_owner,
            claim_owner_key=owner_key,
        )
    with pytest.raises(ValueError, match="lineage_inputs_missing_or_unbound"):
        persist_decision_grade_export(
            store,
            export,
            claim_owner=claim_owner,
            claim_owner_key=owner_key,
            inputs=[
                InputRef(artifact_id=claims_ref.artifact_id, role="claims"),
                InputRef(artifact_id=dag_ref.artifact_id, role="research_dag"),
            ],
        )

    export_ref = persist_decision_grade_export(
        store,
        export,
        claim_owner=claim_owner,
        claim_owner_key=owner_key,
    )
    assert store.get_manifest(export_ref).inputs == decision_grade_export_inputs(export)
    assert (
        apply_current_decision_grade_export(
            store,
            export_ref,
            audience=OutputAudience.MACHINE,
            claim_owner=claim_owner,
            claim_owner_key=owner_key,
            read_limits=_TEST_READ_LIMITS,
            apply=lambda selected, _head, _claims: selected,
        )
        == export
    )


def test_decision_grade_export_v1_projection_replays_but_cannot_be_re_admitted(
    tmp_path,
) -> None:
    claims_ref = _ref("claims", kind="scientist.claim_ledger_v2").model_copy(
        update={"manifest_profile_sha256": "sha256:" + "a" * 64}
    )
    dag_ref = _ref("dag", kind="scientist.research_dag").model_copy(
        update={"manifest_profile_sha256": "sha256:" + "b" * 64}
    )
    claim_owner, owner_key = _stable_owner(_ledger(), claims_ref)
    export = compile_decision_grade_export(
        run_id="run_compiler",
        audience=OutputAudience.MACHINE,
        research_dag_ref=dag_ref,
        claim_owner=claim_owner,
        claim_owner_key=owner_key,
        research_dag=_dag().model_copy(update={"claim_ledger_ref": claims_ref}),
    )
    legacy_projection = export.model_dump(mode="json")
    legacy_projection["schema_version"] = "1.0"
    legacy_projection["payload"]["schema_version"] = "1.0"

    def strip_selector(value):
        if isinstance(value, dict):
            result = {key: strip_selector(item) for key, item in value.items()}
            if {"artifact_id", "kind", "media_type"}.issubset(result):
                result.pop("manifest_profile_sha256", None)
            return result
        if isinstance(value, list):
            return [strip_selector(item) for item in value]
        return value

    legacy_projection["payload"]["trust_provenance"] = strip_selector(
        legacy_projection["payload"]["trust_provenance"]
    )
    legacy_projection["payload"]["trust_provenance"]["schema_version"] = "1.0"
    legacy_projection["payload"]["refs"] = strip_selector(legacy_projection["payload"]["refs"])
    legacy_projection["payload"]["frontend_trust_view"] = strip_selector(
        legacy_projection["payload"]["frontend_trust_view"]
    )

    replayed = DecisionGradeExport.model_validate(legacy_projection)

    assert replayed.schema_version == "1.0"
    assert replayed.model_dump(mode="json") == legacy_projection
    canon_spec = CanonSpec(forbid_floats=False)
    assert to_canonical_bytes(replayed, canon_spec) == to_canonical_bytes(
        legacy_projection, canon_spec
    )
    with pytest.raises(ValueError, match="legacy.*not_current_admission"):
        persist_decision_grade_export(
            FileSystemCAS(tmp_path / "cas"),
            replayed,
            claim_owner=claim_owner,
            claim_owner_key=owner_key,
        )


def test_compiler_rejects_mismatched_run_or_dag_claim_ref() -> None:
    claims_ref = _ref("claims", kind="scientist.claim_ledger_v2")
    dag_ref = _ref("dag", kind="scientist.research_dag")
    claim_owner, owner_key = _stable_owner(_ledger(), claims_ref)

    with pytest.raises(ValueError, match="claim ledger run_id"):
        compile_decision_grade_export(
            run_id="different_run",
            audience=OutputAudience.MACHINE,
            research_dag_ref=dag_ref,
            claim_owner=claim_owner,
            claim_owner_key=owner_key,
            research_dag=_dag(),
        )

    different_ref = _ref("different-claims", kind="scientist.claim_ledger_v2")
    different_owner, different_key = _stable_owner(_ledger(), different_ref)
    with pytest.raises(ValueError, match="claim_ledger_ref"):
        compile_decision_grade_export(
            run_id="run_compiler",
            audience=OutputAudience.MACHINE,
            research_dag_ref=dag_ref,
            claim_owner=different_owner,
            claim_owner_key=different_key,
            research_dag=_dag(),
        )

    legacy_owner, legacy_key = _stable_owner(
        _legacy_ledger_without_dag_ref(),
        claims_ref,
    )
    legacy = compile_decision_grade_export(
        run_id="run_legacy_dag",
        audience=OutputAudience.MACHINE,
        research_dag_ref=dag_ref,
        claim_owner=legacy_owner,
        claim_owner_key=legacy_key,
        research_dag=_legacy_dag_without_claim_ref(),
    )
    assert legacy.payload["trust_provenance"]["claim_count"] == 1


def test_stale_caller_ledger_cannot_bypass_current_head_public_export() -> None:
    current_claims_ref = _ref("claims", kind="scientist.claim_ledger_v2")
    stale_claims_ref = _ref("stale-claims", kind="scientist.claim_ledger_v2")
    dag_ref = _ref("dag", kind="scientist.research_dag")
    claim_owner, owner_key = _stable_owner(_ledger(), current_claims_ref)
    stale_dag = _dag().model_copy(update={"claim_ledger_ref": stale_claims_ref})

    with pytest.raises(ValueError, match="claim_ledger_ref"):
        compile_decision_grade_export(
            run_id="run_compiler",
            audience=OutputAudience.PUBLIC,
            research_dag_ref=dag_ref,
            claim_owner=claim_owner,
            claim_owner_key=owner_key,
            research_dag=stale_dag,
        )

    current = compile_decision_grade_export(
        run_id="run_compiler",
        audience=OutputAudience.PUBLIC,
        research_dag_ref=dag_ref,
        claim_owner=claim_owner,
        claim_owner_key=owner_key,
        research_dag=_dag(),
    )
    assert current.claims_ref == current_claims_ref
    assert current.payload["claim_current_head"]["ledger_artifact_ref"]["artifact_id"] == str(
        current_claims_ref.artifact_id
    )
    assert current.payload["trust_provenance"]["claims_ref"]["artifact_id"] == str(
        current_claims_ref.artifact_id
    )


def test_public_export_rejects_hidden_benchmark_private_refs() -> None:
    claims_ref = _ref("claims", kind="scientist.claim_ledger_v2")
    dag_ref = _ref("dag", kind="scientist.research_dag")
    claim_owner, owner_key = _stable_owner(_ledger(), claims_ref)
    valid = compile_decision_grade_export(
        run_id="run_compiler",
        audience=OutputAudience.PUBLIC,
        research_dag_ref=dag_ref,
        claim_owner=claim_owner,
        claim_owner_key=owner_key,
        research_dag=_dag(),
    ).model_dump(mode="json")
    valid["payload"]["benchmark_note"] = "hidden_holdout_answer_ref"

    with pytest.raises(ValidationError, match="forbidden value"):
        DecisionGradeExport.model_validate(valid)


def test_blockers_cannot_be_silently_omitted() -> None:
    claims_ref = _ref("claims", kind="scientist.claim_ledger_v2")
    dag_ref = _ref("dag", kind="scientist.research_dag")
    claim_owner, owner_key = _stable_owner(_ledger(), claims_ref)
    valid = compile_decision_grade_export(
        run_id="run_compiler",
        audience=OutputAudience.PUBLIC,
        research_dag_ref=dag_ref,
        claim_owner=claim_owner,
        claim_owner_key=owner_key,
        research_dag=_dag(),
    ).model_dump(mode="json")
    valid["omissions"] = []

    with pytest.raises(ValidationError, match="silently omitted"):
        DecisionGradeExport.model_validate(valid)

    unrelated_omission = {
        **valid,
        "omissions": [
            OutputOmissionRecord(
                field_path="claim_ledger_export.claims[claim_draft]",
                audience=OutputAudience.PUBLIC,
                reason="draft claim hidden from public audience",
            ).model_dump(mode="json")
        ],
    }
    with pytest.raises(ValidationError, match="silently omitted"):
        DecisionGradeExport.model_validate(unrelated_omission)

    with pytest.raises(ValidationError, match="cannot be blank"):
        OutputOmissionRecord(
            field_path="blocked_claim_summary.blocked_claims",
            audience=OutputAudience.PUBLIC,
            reason=" ",
        )


def test_reviewer_export_missing_blocked_claims_fails() -> None:
    claims_ref = _ref("claims", kind="scientist.claim_ledger_v2")
    dag_ref = _ref("dag", kind="scientist.research_dag")
    claim_owner, owner_key = _stable_owner(_ledger(), claims_ref)
    invalid = compile_decision_grade_export(
        run_id="run_compiler",
        audience=OutputAudience.REVIEWER,
        research_dag_ref=dag_ref,
        claim_owner=claim_owner,
        claim_owner_key=owner_key,
        research_dag=_dag(),
    ).model_dump(mode="json")
    invalid["payload"]["blocked_claim_summary"]["blocked_claims"] = []
    invalid["payload"]["claim_ledger_export"]["claims"] = [
        row
        for row in invalid["payload"]["claim_ledger_export"]["claims"]
        if row["claim_id"] != "claim_blocked"
    ]

    with pytest.raises(ValidationError, match="must include blocked claims"):
        DecisionGradeExport.model_validate(invalid)


def test_machine_export_requires_refs_and_decision_card_bridge_keeps_legacy_loadable() -> None:
    claims_ref = _ref("claims", kind="scientist.claim_ledger_v2")
    dag_ref = _ref("dag", kind="scientist.research_dag")
    claim_owner, owner_key = _stable_owner(_ledger(), claims_ref)

    with pytest.raises(ValidationError, match="Field required"):
        DecisionGradeExport(
            run_id="run_compiler",
            audience=OutputAudience.MACHINE,
            research_dag_ref=dag_ref,
            payload={"trust_provenance": {}},
        )

    machine = compile_decision_grade_export(
        run_id="run_compiler",
        audience=OutputAudience.MACHINE,
        research_dag_ref=dag_ref,
        claim_owner=claim_owner,
        claim_owner_key=owner_key,
        research_dag=_dag(),
        decision_payload={"policy_summary": "Compiler-backed card."},
    )
    card = DecisionCard.from_decision_grade_export(machine)

    assert card.trust_provenance is not None
    assert card.trust_provenance.claims_ref == str(claims_ref.artifact_id)
    assert "Trust And Provenance" in card.render_markdown()

    legacy_card = DecisionCard.from_packet(
        SimpleNamespace(
            run_id="legacy",
            generated_at="2026-04-28T00:00:00+00:00",
            feedback={"verdict": "APPROVE", "issues": []},
            simulation_results={},
            policy_ir=None,
            diagnostics_summary={},
        )
    )
    assert legacy_card.run_id == "legacy"
    assert legacy_card.trust_provenance is None
