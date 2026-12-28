"""Exercise actual Lex and institutional inputs in the normal local review route."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from _helpers.candidate_mechanism_registry import district_funding_action, district_funding_policy
from _helpers.legal_action_applicability import (
    LEGAL_SCOPE,
    LegalActionFixture,
    LocalSigner,
    build_legal_action_fixture,
    fixture_instrument,
    sign_fixture_act,
)
from _helpers.legal_corpus_review import instant, make_legal_corpus_fixture

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    PutOptions,
    SchemaInfo,
    artifact_ref_for_manifest,
    load_core_json_artifact,
    read_core_json_artifact_bytes,
)
from polisyos.core.artifacts.manifest import input_ref_from_artifact_ref
from polisyos.core.components import ComponentId
from polisyos.core.contracts import ExecPlanRef, Metrics, MetricsRef, SimulationResult
from polisyos.core.contracts.lex import LegalReportRef
from polisyos.core.registry import build_default_registry_bundle
from polisyos.core.run import RunContext
from polisyos.data_forge.read_api.legal import read_legal_source_relation
from polisyos.fabric.claims.backends import resolve_extractor
from polisyos.fabric.claims.persist import persist_claim_set
from polisyos.fabric.claims.types import ChunkContext, ClaimExtractOptions
from polisyos.fabric.docs import DocumentRepresentation
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseRevocation,
    SourceRightsJournal,
    SourceUseRevocation,
)
from polisyos.fabric.world import persist_claim, validate_claim_id
from polisyos.foundry import (
    LegalCorrespondenceRequest,
    LegalSubjectIdentity,
    LegalSubjectMembership,
    LegalSubjectMembershipSource,
    persist_legal_correspondence_result,
    persist_legal_subject_membership_source,
    produce_legal_subject_spine,
    read_legal_correspondence_result,
    recognize_legal_correspondence,
)
from polisyos.ir import NormPack, NormRef, NormRule, RuleType
from polisyos.ir.loading import CitationRef, DocumentRef
from polisyos.ir.world.claim import Claim, ClaimSourceKind
from polisyos.ir.world.doc import DocMeta
from polisyos.ir.world.ids import claim_id_from_payload, doc_fragment_id
from polisyos.lex import execute_legal_corpus_review, read_legal_corpus_review
from polisyos.lex.normpack.assemble_pack import claims_to_norm_rules, persist_norm_pack
from polisyos.lex.normpack.policies import DEFAULT_EXTRACTOR_ID, NORM_CLAIM_SET_KIND
from polisyos.runtime.quality.legal_action_applicability import (
    LegalActionApplicabilityRead,
    LegalActionApplicabilityRequest,
    LegalActionPublicationApplicabilityVerifier,
    LegalActionRule,
    LegalActionTarget,
    LegalActionTrust,
    LegalAppointmentWithdrawal,
    LegalCheckReviewDecision,
    LegalCheckReviewInput,
    LegalCheckReviewMandate,
    LegalCheckReviewSelection,
    LegalCompetenceAppointment,
    LegalCompetenceWindow,
    _same_review_selection,
    execute_legal_action_applicability,
    legal_action_target_digest,
    persist_legal_action_rule,
    persist_legal_appointment_withdrawal,
    persist_legal_check_review_decision,
    persist_legal_check_review_mandate,
    persist_legal_competence_appointment,
    persist_legal_institutional_act,
    persist_legal_notice_acknowledgement,
    read_legal_action_applicability,
)
from polisyos.scientist.governance.continuous.governed_public_record_contracts import (
    PublicationLegalApplicabilityEvidence,
)
from polisyos.scientist.nodes.builtins.governance.legal_check import LegalCheckNode
from polisyos.scientist.nodes.builtins.state_keys import (
    ARTIFACT_SIMULATION_RESULT_REF,
    INPUT_NORM_PACK_REF,
    INPUT_POLICY_SPEC_REF,
    REPORT_LEGAL_REPORT_REF,
)
from polisyos.scientist.orchestration.engine.context import ExecutionContext
from polisyos.scientist.orchestration.engine.executor import WorkflowExecutor
from polisyos.scientist.orchestration.engine.registry import NodeRegistry
from polisyos.scientist.orchestration.engine.state import ExperimentState
from polisyos.scientist.orchestration.engine.workflow_spec import (
    NodeInvocation,
    WorkflowSpec,
)

if TYPE_CHECKING:
    from _helpers.legal_corpus_review import LegalCorpusFixture

    from polisyos.data_forge.read_api.legal import LegalSourceRelationReceipt
    from polisyos.scientist.orchestration.engine import NodeOutcome

pytestmark = pytest.mark.integration

_CLI = (
    sys.executable,
    "-B",
    "-m",
    "tools.ops_runners.runtime_cli",
    "lex",
    "check-action-applicability",
)
_SECOND_OWNER = "test-regional-review-agency"
_A = date(2026, 7, 8)
_B = date(2026, 7, 9)
_AFTER = date(2026, 7, 10)


def _clock(day: date, hour: int) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC)


def _root(tmp_path: Path, case: str) -> Path:
    evidence = os.environ.get("L08_02_EVIDENCE_ROOT")
    path = tmp_path if evidence is None else Path(evidence) / case
    path.mkdir(parents=True, exist_ok=True)
    return path


def _json_artifact(store: FileSystemCAS, value: object, kind: str, schema: str) -> ArtifactRef:
    return store.put_json(
        value,
        PutOptions(
            kind=kind, media_type="application/json", schema=SchemaInfo(name=schema, version="1.0")
        ),
        return_selected_profile=True,
    )


def _replay(
    store: FileSystemCAS, request: LegalActionApplicabilityRequest, trust: LegalActionTrust
) -> LegalActionApplicabilityRead:
    ref = execute_legal_action_applicability(store, request, trust=trust)
    return read_legal_action_applicability(store, ref, trust=trust)


def _run_cli(
    root: Path,
    store: FileSystemCAS,
    selected: LegalActionApplicabilityRequest | ArtifactRef,
    trust: LegalActionTrust,
    label: str,
) -> LegalActionApplicabilityRead:
    trust_path = root / f"{label}-trust.json"
    input_path = root / f"{label}-input.json"
    trust_path.write_text(trust.model_dump_json(indent=2) + "\n")
    input_path.write_text(selected.model_dump_json(indent=2) + "\n")
    mode = "--read" if isinstance(selected, ArtifactRef) else "--request"
    output = subprocess.run(
        [*_CLI, "--cas-root", str(store.root), mode, str(input_path), "--trust", str(trust_path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=45,
    )
    (root / f"{label}-stdout.json").write_text(output.stdout)
    return LegalActionApplicabilityRead.model_validate_json(output.stdout)


def _targets(store: FileSystemCAS) -> tuple[LegalActionTarget, ...]:
    policy = district_funding_policy(
        "public_notice_plan",
        district_funding_action("publish_notice"),
        district_funding_action("retain_records"),
        district_funding_action("publish_other_population"),
    )
    ref = _json_artifact(
        store, policy.model_dump(mode="json"), "ir.policy_spec", "polisyos.ir.PolicySpec"
    )
    return (
        LegalActionTarget(
            step_id="publish_notice",
            policy_ref=ref,
            requirement_id="notice_rule",
            scope=LEGAL_SCOPE,
        ),
        LegalActionTarget(
            step_id="retain_records",
            policy_ref=ref,
            requirement_id="notice_exception",
            scope=LEGAL_SCOPE,
        ),
        LegalActionTarget(
            step_id="publish_other_population",
            policy_ref=ref,
            requirement_id="notice_exception",
            scope=LEGAL_SCOPE.model_copy(update={"population": "nonresidents"}),
        ),
    )


def _appoint(
    case: LegalActionFixture,
    target: LegalActionTarget,
    holder: LocalSigner,
    role: str,
    owner: str,
    start: date,
    end: date,
) -> ArtifactRef:
    value = LegalCompetenceAppointment.model_validate(
        {
            "role": role,
            "institution": owner,
            "holder": holder.name,
            "holder_public_key_pem": holder.public_pem,
            "scope": target.scope,
            "action_ids": (target.step_id,),
            "appointing_instrument_ref": case.instrument_ref,
            "delegation_ref": fixture_instrument(
                case.store, f"{owner} competent for {target.step_id}"
            ),
            "valid_from": start,
            "valid_until": end,
        }
    )
    return case.registrar.sign(case.store, persist_legal_competence_appointment(case.store, value))


def _timed_request(
    case: LegalActionFixture, ref: ArtifactRef, day: date, known_at: datetime
) -> LegalActionApplicabilityRequest:
    return case.request.model_copy(
        update={
            "docket_ref": ref,
            "as_of": day,
            "known_at": known_at,
        }
    )


def test_later_known_norm_revision_limits_exact_action_and_keeps_prior_history(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path, "later-source-revision")
    store = FileSystemCAS(root / "cas")
    case = build_legal_action_fixture(store, tmp_path=root / "sources")
    prior = read_legal_action_applicability(store, case.ref, trust=case.trust)
    target = case.request.targets[0]
    assert prior.actions[0].status == "admissible"
    assert prior.authoritative_for == "local_scoped_legal_applicability"
    assert "publication" in prior.may_not_use_for

    altered_target = target.model_copy(
        update={"scope": target.scope.model_copy(update={"purpose": "different-action-purpose"})}
    )
    assert legal_action_target_digest(target) != legal_action_target_digest(altered_target)

    later_as_of = case.request.as_of + timedelta(days=40)
    later_known_at = case.request.known_at + timedelta(days=40)
    later_request = case.request.model_copy(
        update={"as_of": later_as_of, "known_at": later_known_at}
    )
    later_ref = execute_legal_action_applicability(store, later_request, trust=case.trust)
    later = read_legal_action_applicability(store, later_ref, trust=case.trust)

    assert later.actions[0].status == "conditional"
    assert later.actions[0].reason == "legal_action_revised_source_requires_new_selection"
    assert later.actions[0].source_status == "later_relevant_source_known"
    assert later.actions[0].relation_ref is None
    assert read_legal_action_applicability(store, case.ref, trust=case.trust) == prior


def test_publication_applicability_replay_binds_action_and_refuses_local_authority(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path, "publication-applicability")
    store = FileSystemCAS(root / "cas")
    case = build_legal_action_fixture(store, tmp_path=root / "sources")
    read = read_legal_action_applicability(store, case.ref, trust=case.trust)
    action = read.actions[0]
    assert action.relation_ref is not None
    evidence = PublicationLegalApplicabilityEvidence(
        assessment_ref=case.ref,
        corpus_ref=case.request.corpus_ref,
        docket_ref=case.request.docket_ref,
        source_relation_ref=action.relation_ref,
        target_digest=legal_action_target_digest(action.target),
        rule_version=read.rule_version,
    )
    verifier = LegalActionPublicationApplicabilityVerifier(store, case.trust)
    packet_ref = action.target.policy_ref
    issued_at = datetime(2026, 7, 8, 9, tzinfo=UTC)

    check = verifier.replay(evidence, decision_packet_ref=packet_ref, issued_at=issued_at)
    assert check.disposition == "limited"
    assert check.reason_code == "local_assessment_not_publication_authority"

    changed_target = evidence.model_copy(update={"target_digest": "sha256:" + "a" * 64})
    mismatch = verifier.replay(changed_target, decision_packet_ref=packet_ref, issued_at=issued_at)
    assert mismatch.disposition == "blocked"
    assert mismatch.reason_code == "assessment_binding_mismatch"

    changed_source = evidence.model_copy(
        update={
            "source_relation_ref": action.relation_ref.model_copy(
                update={"artifact_id": "sha256:" + "e" * 64}
            )
        }
    )
    source_mismatch = verifier.replay(
        changed_source, decision_packet_ref=packet_ref, issued_at=issued_at
    )
    assert source_mismatch.disposition == "blocked"
    assert source_mismatch.reason_code == "assessment_binding_mismatch"

    stale = verifier.replay(
        evidence,
        decision_packet_ref=packet_ref,
        issued_at=datetime(2026, 7, 9, 9, tzinfo=UTC),
    )
    assert stale.disposition == "limited"
    assert stale.reason_code == "assessment_not_current"


def test_independent_calendar_precise_transition_mandate_expiry_and_history(tmp_path: Path) -> None:
    root = _root(tmp_path, "transition")
    store = FileSystemCAS(root / "cas")
    actions = _targets(store)
    case = build_legal_action_fixture(store, targets=actions, tmp_path=root / "sources")
    source = case.rule.windows[0]
    window_a = source.model_copy(update={"until_on": _B, "reason": "district charter competence"})
    window_b = LegalCompetenceWindow(
        from_on=_B,
        until_on=date(2026, 7, 15),
        external_owner=_SECOND_OWNER,
        requires_act=True,
        requires_notice=True,
        continuing_appointment_required=True,
        reason="appeal office succeeds district office at transition",
    )
    rule = case.rule.model_copy(update={"windows": (window_a, window_b)})
    rule_ref = case.reviewer.sign(store, persist_legal_action_rule(store, rule))
    reviewer_ref = _appoint(
        case, actions[1], case.reviewer, "provision_reviewer", "test-review-panel", _A, _AFTER
    )
    corpus = read_legal_corpus_review(store, case.request.corpus_ref, trust=case.trust.corpus_trust)
    segment = next(part for part in corpus.segments if part.start <= _A < part.end)
    exception = next(
        row.relation for row in segment.rows if row.requirement_id == "notice_exception"
    )
    assert exception is not None
    exception_rule = LegalActionRule(
        target=actions[1],
        relation_ref=exception.relation_ref,
        review_appointment_ref=reviewer_ref,
        reviewed_at=_clock(_A, 7),
        rule_version="resident-review-exception-v1",
        commencement_on=_B,
        windows=(
            LegalCompetenceWindow(
                from_on=_B,
                until_on=date(2026, 7, 11),
                external_owner="test-resident-review-office",
                requires_act=False,
                requires_notice=False,
                reason="resident transition exception",
            ),
        ),
    )
    exception_ref = case.reviewer.sign(store, persist_legal_action_rule(store, exception_rule))
    act_a, signed_a = sign_fixture_act(
        store, case.issuer, case.act.model_copy(update={"rule_ref": rule_ref})
    )
    notice_a = case.recipient.sign(
        store,
        persist_legal_notice_acknowledgement(
            store,
            case.notice.model_copy(update={"act_ref": act_a}),
        ),
    )
    issuer_b = LocalSigner.make("test-appointed-substitute")
    issuer_b_ref = _appoint(case, actions[0], issuer_b, "issuer", _SECOND_OWNER, _B, _AFTER)
    docket_a = case.docket.model_copy(
        update={
            "appointment_refs": (*case.docket.appointment_refs, reviewer_ref, issuer_b_ref),
            "rule_refs": (rule_ref, exception_ref),
            "act_refs": (act_a,),
            "notice_refs": (notice_a,),
        }
    )
    head_a, trust_a = case.publish(docket_a)
    request_a = _timed_request(case, head_a, _A, _clock(_A, 10))
    before = _run_cli(root, store, request_a, trust_a, "before")

    signed_b = signed_a.model_copy(
        update={
            "appointment_ref": issuer_b_ref,
            "issued_at": _clock(_B, 8),
            "effective_from": _B,
        }
    )
    act_b, signed_b = sign_fixture_act(store, issuer_b, signed_b)
    notice_b = case.recipient.sign(
        store,
        persist_legal_notice_acknowledgement(
            store,
            case.notice.model_copy(update={"act_ref": act_b, "noticed_at": _clock(_B, 9)}),
        ),
    )
    docket_b = docket_a.model_copy(
        update={
            "previous_ref": head_a,
            "published_at": _clock(_B, 10),
            "act_refs": (act_a, act_b),
            "notice_refs": (notice_a, notice_b),
        }
    )
    head_b, trust_b = case.publish(docket_b)
    request_b = _timed_request(case, head_b, _B, _clock(_B, 11))
    boundary = _run_cli(root, store, request_b, trust_b, "at-transition")
    assert _run_cli(root, store, boundary.result_ref, trust_b, "at-transition-fresh") == boundary
    expiry = _replay(store, _timed_request(case, head_b, _AFTER, _clock(_AFTER, 11)), trust_b)

    revoked = signed_b.model_copy(
        update={
            "operation": "revoke",
            "revokes_ref": act_b,
            "issued_at": _clock(_B, 13),
        }
    )
    revoked_ref, _ = sign_fixture_act(store, issuer_b, revoked)
    docket_r = docket_b.model_copy(
        update={
            "previous_ref": head_b,
            "published_at": _clock(_B, 14),
            "act_refs": (*docket_b.act_refs, revoked_ref),
        }
    )
    head_r, trust_r = case.publish(docket_r)
    current = _replay(store, _timed_request(case, head_r, _B, _clock(_B, 15)), trust_r)
    historical = _run_cli(root, store, boundary.result_ref, trust_r, "at-transition-historical")
    assert historical.docket_state == "historical"
    assert historical.actions == boundary.actions
    assert current.actions[0].reason == "legal_act_revoked"
    assert current.actions[0].act_refs == (act_b, revoked_ref)
    assert current.actions[1:] == boundary.actions[1:]
    withdrawn = case.registrar.sign(
        store,
        persist_legal_appointment_withdrawal(
            store,
            LegalAppointmentWithdrawal(
                appointment_ref=issuer_b_ref,
                instrument_ref=fixture_instrument(store, "withdraw B"),
                recorded_at=_clock(_B, 13),
                effective_from=_B,
                reason="designation of the temporary substitute withdrawn",
            ),
        ),
    )
    head_w, trust_w = case.publish(
        docket_b.model_copy(
            update={
                "previous_ref": head_b,
                "published_at": _clock(_B, 14),
                "withdrawal_refs": (withdrawn,),
            }
        )
    )
    withdrawal = _replay(store, _timed_request(case, head_w, _B, _clock(_B, 15)), trust_w)
    assert withdrawal.actions[0].reason == "legal_issuer_delegation_withdrawn"
    assert withdrawal.actions[0].withdrawal_refs == (withdrawn,)
    assert withdrawal.actions[1:] == boundary.actions[1:]

    expected = [
        ("2026-07-08", "test-north-executive", "admissible", "conditional", "conditional"),
        ("2026-07-09", "test-regional-review-agency", "admissible", "admissible", "conditional"),
        ("2026-07-10", "test-regional-review-agency", "conditional", "admissible", "conditional"),
    ]
    observations = [
        (
            report.request.as_of.isoformat(),
            report.actions[0].external_owner,
            *(action.status for action in report.actions),
        )
        for report in (before, boundary, expiry)
    ]
    assert observations == expected
    assert before.actions[1].reason == "law_commencement_pending"
    assert boundary.actions[1].reason == "reviewed_scoped_exception"
    assert boundary.actions[2].reason == "legal_action_corpus_scope_mismatch"
    assert expiry.actions[0].reason == "legal_issuer_delegation_expired"
    assert expiry.actions[0].expired_appointment_refs == (issuer_b_ref,)
    with pytest.raises(ValueError, match="newer_docket_available"):
        _replay(store, request_b.model_copy(update={"known_at": _clock(_B, 15)}), trust_r)
    head_drop, trust_drop = case.publish(
        docket_r.model_copy(
            update={
                "act_refs": (act_a, revoked_ref),
            }
        )
    )
    with pytest.raises(ValueError, match="ancestry_mismatch"):
        _replay(store, _timed_request(case, head_drop, _B, _clock(_B, 15)), trust_drop)
    (root / "independent-calendar.json").write_text(
        json.dumps(
            {
                "columns": ["as_of", "owner", "notice", "resident_exception", "nonresident"],
                "expected": expected,
                "observed": observations,
                "active_after_revocation": current.model_dump(mode="json"),
                "active_after_delegation_withdrawal": withdrawal.model_dump(mode="json"),
                "expired_delegation": expiry.model_dump(mode="json"),
            },
            indent=2,
        )
        + "\n"
    )


def test_signature_cannot_replace_exact_recipient_territory_edition_time_or_role(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path, "discrimination")
    store = FileSystemCAS(root / "cas")
    case = build_legal_action_fixture(store, targets=_targets(store), tmp_path=root / "sources")
    original = read_legal_action_applicability(store, case.ref, trust=case.trust)
    assert original.actions[0].status == original.actions[1].status == "admissible"
    step = case.act.target
    wrong_edition = _json_artifact(
        store,
        district_funding_policy(
            "public_notice_plan", district_funding_action("publish_notice", rate=".5")
        ).model_dump(mode="json"),
        "ir.policy_spec",
        "polisyos.ir.PolicySpec",
    )
    variants = {
        "wrong_recipient": {"scope": step.scope.model_copy(update={"recipient": "wrong-board"})},
        "wrong_territory": {"scope": step.scope.model_copy(update={"territory": "south"})},
        "wrong_edition": {"policy_ref": wrong_edition},
    }
    outcomes = {}
    for label in (*variants, "late_notice", "unverified_issuer", "wrong_act_source"):
        docket = case.docket
        if label in variants:
            false_target = step.model_copy(update=variants[label])
            ref = case.issuer.sign(
                store,
                persist_legal_institutional_act(
                    store,
                    case.act.model_copy(update={"target": false_target}),
                ),
            )
            docket = docket.model_copy(update={"act_refs": (ref, *docket.act_refs[1:])})
        elif label == "late_notice":
            ref = case.recipient.sign(
                store,
                persist_legal_notice_acknowledgement(
                    store,
                    case.notice.model_copy(update={"noticed_at": _clock(_A, 18)}),
                ),
            )
            docket = docket.model_copy(update={"notice_refs": (ref, *docket.notice_refs[1:])})
        elif label == "unverified_issuer":
            ref = case.issuer.sign(
                store,
                persist_legal_institutional_act(
                    store,
                    case.act.model_copy(
                        update={"appointment_ref": case.rule.review_appointment_ref}
                    ),
                ),
            )
            docket = docket.model_copy(update={"act_refs": (ref, *docket.act_refs[1:])})
        else:
            ref = case.issuer.sign(
                store,
                persist_legal_institutional_act(
                    store,
                    case.act.model_copy(update={"instrument_ref": case.instrument_ref}),
                ),
            )
            docket = docket.model_copy(update={"act_refs": (ref, *docket.act_refs[1:])})
        head, trust = case.publish(docket)
        result = _replay(store, _timed_request(case, head, _A, _clock(_A, 10)), trust)
        assert result.actions[0].status == "conditional", label
        assert result.actions[1:] == original.actions[1:], label
        outcomes[label] = result.actions[0].reason
    assert outcomes["late_notice"] == "required_notice_not_established"
    denial, _ = sign_fixture_act(
        store, case.issuer, case.act.model_copy(update={"operation": "deny"})
    )
    denial_notice = case.recipient.sign(
        store,
        persist_legal_notice_acknowledgement(
            store,
            case.notice.model_copy(update={"act_ref": denial}),
        ),
    )
    conflict_head, conflict_trust = case.publish(
        case.docket.model_copy(
            update={
                "act_refs": (*case.docket.act_refs, denial),
                "notice_refs": (*case.docket.notice_refs, denial_notice),
            }
        )
    )
    conflict = _replay(
        store,
        _timed_request(case, conflict_head, _A, _clock(_A, 10)),
        conflict_trust,
    )
    assert conflict.actions[0].status == conflict.actions[0].competence_status == "contested"
    assert conflict.actions[1:] == original.actions[1:]
    (root / "signed-falsifiers.json").write_text(
        json.dumps(
            {
                **outcomes,
                "conflicting_signed_acts": conflict.actions[0].reason,
            },
            indent=2,
        )
        + "\n"
    )


def _norm_pack(store: FileSystemCAS, pack_id: str = "controlled.notice") -> ArtifactRef:
    citation = CitationRef(
        doc=DocumentRef(doc_id="doc.notice_act", doc_version_id="docv.n1"),
        fragment_id="frag.section_8",
    )
    pack = NormPack(
        pack_id=pack_id,
        jurisdiction="test",
        effective_date=_A.isoformat(),
        norms=[
            NormRule(
                norm_id="controlled.notice_days",
                rule_type=RuleType.OBLIGATION,
                description="The prior notice period must be at least fourteen days.",
                provision_refs=[NormRef(provision_id="frag.section_8", citations=[citation])],
                backend_metadata={
                    "predicate_id": "notice_days",
                    "operator": ">=",
                    "value_decimal": "14",
                    "value_text": "14",
                    "unit_id": None,
                },
            )
        ],
    )
    return _json_artifact(
        store, pack.model_dump(mode="json"), "lex.norm_pack", "polisyos.ir.NormPack"
    )


class _ReportLostAfterCalculation(LegalCheckNode):
    def execute(self, ctx: ExecutionContext, state: ExperimentState) -> NodeOutcome:
        completed = super().execute(ctx, state)
        assert completed.status == "ok"
        del completed.state.reports_index[REPORT_LEGAL_REPORT_REF]
        return completed.model_copy(
            update={
                "artifacts": [ref for ref in completed.artifacts if ref.kind != "lex.legal_report"],
            }
        )


def _native_run(
    case: LegalActionFixture,
    root: Path,
    norm_pack_ref: ArtifactRef,
    run_id: str,
    node: LegalCheckNode,
    *,
    provide_jurisdiction: bool = True,
    rule_id: str = "controlled.notice_days",
    metric_value: str = "15",
) -> LegalCheckReviewSelection:
    store = case.store
    target = case.request.targets[0]
    bundle = build_default_registry_bundle(store).bundle_ref
    bundle = artifact_ref_for_manifest(store.get_manifest(bundle))
    run = RunContext.start(store=store, registry_bundle=bundle, run_id=run_id)
    metrics = _json_artifact(
        store,
        Metrics(values={"notice_days": metric_value}).model_dump(mode="json"),
        "foundry.metrics",
        "polisyos.core.Metrics",
    )
    sim = _json_artifact(
        store,
        SimulationResult(
            exec_plan_ref=ExecPlanRef(artifact_id="sha256:" + "e" * 64),
            metrics_ref=MetricsRef.model_validate(metrics.model_dump()),
        ).model_dump(mode="json"),
        "foundry.simulation_result",
        "polisyos.core.SimulationResult",
    )
    registry = NodeRegistry()
    registry.register(node)
    workflow = WorkflowSpec(
        workflow_id="controlled_legal_review",
        nodes=[
            NodeInvocation(
                alias="legal_check",
                node_id=ComponentId.parse("scientist.node_legal_check@1.0.1"),
            )
        ],
    )
    params = {"as_of": _A.isoformat(), "fact_log_root": str(root / run_id / "facts")}
    if provide_jurisdiction:
        params["jurisdiction"] = "TEST"
    state = ExperimentState(
        run_id=run_id,
        execution_profile="research",
        params=params,
        inputs={INPUT_POLICY_SPEC_REF: target.policy_ref, INPUT_NORM_PACK_REF: norm_pack_ref},
        artifacts_index={ARTIFACT_SIMULATION_RESULT_REF: sim},
    )
    executed = WorkflowExecutor(
        ExecutionContext(store=store, run=run, logger=logging.getLogger(__name__)),
        registry,
    ).execute(workflow, state)
    assert executed.run_ref is not None
    return LegalCheckReviewSelection(
        target=target,
        run_id=run_id,
        rule_id=rule_id,
        as_of=_A,
        run_ref=executed.run_ref,
        finalization_ref=run.read_runtime_workflow_finalization_ref(),
        report_ref=executed.state.reports_index.get(REPORT_LEGAL_REPORT_REF),
        norm_pack_ref=norm_pack_ref,
    )


def test_native_legal_execution_requires_independent_exact_report_mandate(tmp_path: Path) -> None:
    root = _root(tmp_path, "native-legal-check")
    store = FileSystemCAS(root / "cas")
    case = build_legal_action_fixture(store, tmp_path=root / "sources")
    pack = _norm_pack(store)
    skipped = _native_run(
        case,
        root,
        pack,
        "controlled_legal_skip",
        LegalCheckNode(),
        provide_jurisdiction=False,
    )
    lost = _native_run(
        case,
        root,
        pack,
        "controlled_legal_missing_report",
        _ReportLostAfterCalculation(),
    )
    completed = _native_run(case, root, pack, "controlled_legal_complete", LegalCheckNode())
    ref = completed.report_ref
    assert ref is not None and ref.manifest_profile_sha256 is not None
    typed_report_ref = LegalReportRef.model_validate(ref.model_dump(mode="json"))
    completed = completed.model_copy(update={"report_ref": typed_report_ref})
    assert input_ref_from_artifact_ref(pack, role="norm_pack") in store.get_manifest(ref).inputs
    assert (
        input_ref_from_artifact_ref(completed.target.policy_ref, role="policy_spec")
        in store.get_manifest(ref).inputs
    )
    reviewed_at = datetime.now(UTC) + timedelta(seconds=2)
    reviewer = LocalSigner.make("test-external-normpack-reviewer")
    end = reviewed_at.date() + timedelta(days=1)
    appointment_ref = _appoint(
        case,
        completed.target,
        reviewer,
        "legal_check_reviewer",
        "test-independent-normpack-review",
        reviewed_at.date(),
        end,
    )
    mandate = LegalCheckReviewMandate(
        selection=completed,
        review_appointment_ref=appointment_ref,
        valid_from=reviewed_at.date(),
        valid_until=end,
    )
    mandate_ref = case.registrar.sign(store, persist_legal_check_review_mandate(store, mandate))
    decision = LegalCheckReviewDecision(
        mandate_ref=mandate_ref,
        reviewed_at=reviewed_at,
        disposition="confirm",
    )
    decision_ref = reviewer.sign(store, persist_legal_check_review_decision(store, decision))
    wrong_signed_decision = case.issuer.sign(
        store,
        persist_legal_check_review_decision(
            store,
            decision.model_copy(update={"reviewed_at": reviewed_at - timedelta(seconds=1)}),
        ),
    )
    docket_ref, trust = case.publish(
        case.docket.model_copy(
            update={
                "previous_ref": case.request.docket_ref,
                "published_at": reviewed_at,
                "appointment_refs": (*case.docket.appointment_refs, appointment_ref),
                "mandate_refs": (mandate_ref,),
                "decision_refs": (decision_ref, wrong_signed_decision),
            }
        )
    )
    base = _timed_request(case, docket_ref, _A, reviewed_at)
    selected_input = LegalCheckReviewInput(
        selection=completed,
        mandate_ref=mandate_ref,
        decision_ref=decision_ref,
    )
    direct_request = base.model_copy(update={"legal_checks": (selected_input,)})
    direct_result_ref = execute_legal_action_applicability(store, direct_request, trust=trust)
    direct_read = read_legal_action_applicability(store, direct_result_ref, trust=trust)
    assert direct_read.legal_checks[0].authority_status == "confirmed"
    assert direct_read.legal_checks[0].verified_mandate_ref == mandate_ref
    assert direct_read.legal_checks[0].verified_decision_ref == decision_ref

    wrong_profile_selection = completed.model_copy(
        update={
            "report_ref": typed_report_ref.model_copy(
                update={"manifest_profile_sha256": "sha256:" + "0" * 64}
            )
        }
    )
    reread_selection = LegalCheckReviewSelection.model_validate(completed.model_dump(mode="json"))
    assert _same_review_selection(completed, reread_selection)
    assert not _same_review_selection(completed, wrong_profile_selection)
    wrong_profile_input = selected_input.model_copy(update={"selection": wrong_profile_selection})
    link_only = completed.model_copy(update={"run_ref": None, "finalization_ref": None})
    absent = link_only.model_copy(update={"report_ref": None})
    checks = (
        LegalCheckReviewInput(selection=link_only),
        LegalCheckReviewInput(selection=skipped),
        LegalCheckReviewInput(selection=lost),
        selected_input,
        wrong_profile_input,
        LegalCheckReviewInput(selection=absent),
        selected_input.model_copy(update={"mandate_ref": None}),
        selected_input.model_copy(update={"decision_ref": wrong_signed_decision}),
        selected_input.model_copy(
            update={
                "selection": completed.model_copy(
                    update={
                        "norm_pack_ref": _norm_pack(store, "controlled.other_norm_pack"),
                    }
                )
            }
        ),
        selected_input.model_copy(
            update={
                "selection": completed.model_copy(
                    update={
                        "rule_id": "controlled.unselected_rule",
                    }
                )
            }
        ),
        selected_input.model_copy(
            update={
                "selection": completed.model_copy(
                    update={
                        "run_id": "wrong_run_keeps_the_same_report",
                    }
                )
            }
        ),
        selected_input.model_copy(
            update={
                "selection": completed.model_copy(
                    update={"finalization_ref": lost.finalization_ref}
                ),
            }
        ),
    )
    request = base.model_copy(update={"legal_checks": checks})
    result = _run_cli(root, store, request, trust, "fg25-native")
    observed = [(row.execution_status, row.authority_status) for row in result.legal_checks]
    expected = [
        ("link_only", "blocked"),
        ("not_executed", "blocked"),
        ("executed_without_report", "blocked"),
        ("executed_with_report", "confirmed"),
        ("executed_without_report", "blocked"),
        ("absent", "blocked"),
        ("executed_with_report", "blocked"),
        ("executed_with_report", "blocked"),
        ("executed_with_report", "blocked"),
        ("executed_with_report", "blocked"),
        ("link_only", "blocked"),
        ("link_only", "blocked"),
    ]
    assert observed == expected
    assert result.legal_checks[3].external_owner == "test-independent-normpack-review"
    assert result.legal_checks[3].rule_finding_status == "PASS"
    assert _run_cli(root, store, result.result_ref, trust, "fg25-native-fresh") == result
    wrong_target = completed.target.model_copy(
        update={
            "scope": completed.target.scope.model_copy(update={"recipient": "other-review-board"}),
        }
    )
    wrong_scope = selected_input.model_copy(
        update={
            "selection": completed.model_copy(update={"target": wrong_target}),
        }
    )
    wrong_request = base.model_copy(
        update={"targets": (wrong_target,), "legal_checks": (wrong_scope,)}
    )
    mismatch = _replay(store, wrong_request, trust).legal_checks[0]
    assert mismatch.execution_status == "executed_with_report"
    assert mismatch.authority_status == "blocked"
    (root / "fg25-independent-oracle.json").write_text(
        json.dumps(
            {
                "expected": expected,
                "observed": observed,
                "wrong_scope": mismatch.model_dump(mode="json"),
            },
            indent=2,
        )
        + "\n"
    )


def _numeric_source_corpus(store: FileSystemCAS, root: Path) -> LegalCorpusFixture:
    corpus = make_legal_corpus_fixture(root, store=store, start=_A - timedelta(days=2))
    prose = corpus.versions["notice_v1"]
    version = corpus.source.version(
        "numeric-notice",
        target=prose.target.model_copy(update={"version_id": "n1-review-count"}),
        level="statute",
        quote="norm: notice_days >= 14",
        starts=prose.effective_from,
        known=prose.known_at.date(),
        dependencies=prose.dependencies,
    )
    profile = corpus.profile.model_copy(
        update={
            "requirements": tuple(
                requirement.model_copy(
                    update={
                        "versions": tuple(
                            version if v == prose else v for v in requirement.versions
                        )
                    }
                )
                if requirement.requirement_id == "notice_rule"
                else requirement
                for requirement in corpus.profile.requirements
            ),
        },
    )
    versions = {**corpus.versions, "notice_v1": version}
    request = corpus.request.model_copy(
        update={
            "profile_ref": corpus.source.sign_profile(profile),
            "relation_refs": tuple(v.relation_ref for v in versions.values()),
        }
    )
    ref = execute_legal_corpus_review(store, request, trust=corpus.trust)
    return replace(corpus, profile=profile, request=request, versions=versions, review_ref=ref)


def _numeric_source_claim(
    store: FileSystemCAS,
    relation: LegalSourceRelationReceipt,
    reviewer: LocalSigner,
) -> tuple[Claim, ArtifactRef, str]:
    source = DocumentRepresentation.model_validate_json(
        read_core_json_artifact_bytes(store, relation.source_ref)
    )
    meta = DocMeta.model_validate(load_core_json_artifact(store, source.doc_meta_ref))
    assert source.normalized_ref is not None
    text = load_core_json_artifact(store, source.normalized_ref)["text"]
    locator = relation.span.locator
    assert locator.offset_start is not None and locator.offset_end is not None
    quoted = text[locator.offset_start : locator.offset_end]
    assert quoted == relation.span.quote
    quote_ref = store.put_bytes(
        quoted.encode("utf-8"),
        PutOptions(
            kind="test.reviewed_legal_quote",
            media_type="text/plain",
            inputs=[input_ref_from_artifact_ref(relation.relation_ref, role="reviewed_source")],
        ),
    )
    quote_hash = str(quote_ref.artifact_id)
    fragment_id = doc_fragment_id(
        doc_version_id=relation.doc_version_id, locator=locator, text_artifact_id=quote_hash
    )
    extractor_id, extract = resolve_extractor(DEFAULT_EXTRACTOR_ID)
    (candidate,) = extract(
        ctx=ChunkContext(
            fragment_id, relation.doc_version_id, locator.offset_start, locator.offset_end, quoted
        ),
        meta=meta,
        normalized_text=text,
        options=ClaimExtractOptions(require_chunks=False, build_evidence=False),
    )
    assert relation.effective_from is not None
    payload = {
        "predicate_id": candidate.predicate_id,
        "subject_id": "lex.norm",
        "value_text": candidate.value_text,
        "value_decimal": candidate.value_decimal,
        "unit_id": candidate.unit_id,
        "confidence": candidate.confidence,
        "source_kind": ClaimSourceKind.DOC,
        "citations": [
            CitationRef(
                doc=DocumentRef(
                    doc_id=source.doc_source_id,
                    doc_version_id=source.doc_version_id,
                    doc_version_ref=str(relation.source_ref.artifact_id),
                ),
                fragment_id=fragment_id,
                locator=locator,
                quote_hash=quote_hash,
                evidence_ref=str(relation.relation_ref.artifact_id),
            ).model_dump(),
        ],
        "jurisdiction": relation.scope.jurisdiction,
        "domain": relation.scope.domain,
        "valid_from": instant(relation.effective_from),
        "qualifiers": candidate.qualifiers,
        "props": candidate.props,
    }
    claim = Claim.model_validate(
        {"claim_id": claim_id_from_payload(claim_payload=payload), **payload}
    )
    validate_claim_id(claim)
    ref = artifact_ref_for_manifest(store.get_manifest(persist_claim(store, claim)))
    return claim, reviewer.sign(store, ref), extractor_id


def test_native_numeric_review_replays_exact_source_claim_and_current_rights(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path, "numeric-source-legal-check")
    store = FileSystemCAS(root / "cas")
    corpus = _numeric_source_corpus(store, root / "sources")
    case = build_legal_action_fixture(store, tmp_path=root / "sources", corpus=corpus)
    relation = read_legal_source_relation(
        store, corpus.versions["notice_v1"].relation_ref, trust=corpus.trust.source_trust
    )
    reviewer = LocalSigner.make("test-external-numeric-source-reviewer")
    claim, claim_ref, extractor = _numeric_source_claim(store, relation, reviewer)
    assert (claim.predicate_id, claim.qualifiers["op"], claim.value_text, claim.unit_id) == (
        "notice_days",
        ">=",
        "14",
        None,
    )
    claim_set = persist_claim_set(
        cas=store,
        payload={
            "claims": [
                {"claim_id": claim.claim_id, "claim_artifact_id": str(claim_ref.artifact_id)}
            ]
        },
        kind=NORM_CLAIM_SET_KIND,
        schema_name=NORM_CLAIM_SET_KIND,
        schema_version="1.0",
        inputs=[("claim", str(claim_ref.artifact_id))],
    )
    norms = claims_to_norm_rules(
        claims_by_id={claim.claim_id: claim},
        canonical_claim_ids=[claim.claim_id],
        jurisdiction_norm="test",
        conflict_set_by_winner={},
        trust_by_target={},
        extractor_id_by_claim={claim.claim_id: extractor},
    )
    (norm,) = norms
    pack = NormPack(
        pack_id="controlled.source", jurisdiction="test", effective_date=_A.isoformat(), norms=norms
    )
    changed = norm.model_copy(
        update={
            "backend_metadata": {**norm.backend_metadata, "value_decimal": "21", "value_text": "21"}
        }
    )
    selections = []
    for label, edition, metric_value in (
        ("source_confirmed", pack, "15"),
        ("source_threshold_changed", pack.model_copy(update={"norms": [changed]}), "15"),
        ("strict_nonnumeric_observation", pack, "unavailable"),
    ):
        pack_id = persist_norm_pack(
            cas=store,
            norm_pack=edition,
            provision_index_artifact_ids=[],
            claim_set_artifact_ids=[claim_set],
            conflict_resolution_artifact_ids=[],
            trust_assessment_artifact_ids=[],
        )
        selected_pack = artifact_ref_for_manifest(store.get_manifest(pack_id))
        node = _native_run(
            case,
            root,
            selected_pack,
            label,
            LegalCheckNode(),
            rule_id=claim.claim_id,
            metric_value=metric_value,
        )
        payload = node.model_dump()
        assert {"lex_relation_ref", "threshold_claim_ref"}.isdisjoint(payload)
        selections.append(
            LegalCheckReviewSelection.model_validate(
                {
                    **payload,
                    "lex_relation_ref": relation.relation_ref,
                    "threshold_claim_ref": claim_ref,
                }
            )
        )
    exact, wrong_number, invalid_observation = selections
    assert invalid_observation.report_ref is not None
    report = load_core_json_artifact(store, invalid_observation.report_ref)
    (finding,) = report["findings"]
    assert finding["status"] == "FAIL"
    assert finding["rationale"]["comparison"] == {"reason": "type_mismatch", "result": None}
    selected_ref = relation.relation_ref
    source_manifest = store.get_manifest(selected_ref)
    alternate_ref = store.put_json(
        load_core_json_artifact(store, selected_ref),
        PutOptions(
            kind=selected_ref.kind,
            media_type=selected_ref.media_type,
            schema=source_manifest.artifact_schema,
            inputs=source_manifest.inputs,
        ),
        return_selected_profile=True,
    )
    assert alternate_ref.artifact_id == selected_ref.artifact_id
    assert alternate_ref.manifest_profile_sha256 != selected_ref.manifest_profile_sha256
    wrong_source = exact.model_copy(update={"lex_relation_ref": alternate_ref})
    with pytest.raises(ValueError, match="legal_check_source_basis_incomplete"):
        LegalCheckReviewSelection.model_validate(
            {**exact.model_dump(), "threshold_claim_ref": None}
        )

    reviewed_at = datetime.now(UTC) + timedelta(seconds=2)
    start, end = reviewed_at.date(), reviewed_at.date() + timedelta(days=1)
    appointment = _appoint(
        case,
        exact.target,
        reviewer,
        "legal_check_reviewer",
        "test-independent-numeric-review",
        start,
        end,
    )
    checks = []
    for selection in (exact, wrong_number, wrong_source, invalid_observation):
        mandate = LegalCheckReviewMandate(
            selection=selection,
            review_appointment_ref=appointment,
            valid_from=start,
            valid_until=end,
        )
        mandate_ref = case.registrar.sign(store, persist_legal_check_review_mandate(store, mandate))
        decision = LegalCheckReviewDecision(
            mandate_ref=mandate_ref, reviewed_at=reviewed_at, disposition="confirm"
        )
        decision_ref = reviewer.sign(store, persist_legal_check_review_decision(store, decision))
        checks.append(
            LegalCheckReviewInput(
                selection=selection, mandate_ref=mandate_ref, decision_ref=decision_ref
            )
        )
    docket_ref, trust = case.publish(
        case.docket.model_copy(
            update={
                "previous_ref": case.request.docket_ref,
                "published_at": reviewed_at,
                "appointment_refs": (*case.docket.appointment_refs, appointment),
                "mandate_refs": tuple(check.mandate_ref for check in checks),
                "decision_refs": tuple(check.decision_ref for check in checks),
            }
        )
    )
    request = _timed_request(case, docket_ref, _A, reviewed_at).model_copy(
        update={"legal_checks": tuple(checks)}
    )
    observed = _replay(store, request, trust)
    assert [
        (row.execution_status, row.rule_finding_status, row.authority_status, row.reason)
        for row in observed.legal_checks
    ] == [
        (
            "executed_with_report",
            "PASS",
            "confirmed",
            "legal_check_exact_source_claim_review_verified",
        ),
        ("executed_with_report", "FAIL", "blocked", "legal_check_source_claim_unqualified"),
        ("executed_with_report", "PASS", "blocked", "legal_check_source_claim_unqualified"),
        ("executed_with_report", "FAIL", "blocked", "legal_check_source_claim_unqualified"),
    ]
    manifest = store.get_manifest(observed.result_ref)
    assert (
        input_ref_from_artifact_ref(claim_ref, role="legal_check_threshold_claim")
        in manifest.inputs
    )
    assert (
        input_ref_from_artifact_ref(selected_ref, role="legal_check_lex_relation")
        in manifest.inputs
    )

    fresh = FileSystemCAS(store.root)
    assert read_legal_action_applicability(fresh, observed.result_ref, trust=trust) == observed
    source = corpus.source
    rights = SourceRightsJournal(
        trust.corpus_trust.source_trust.rights_journal_path,
        holder_keys={source.holder: source.holder_key.public_key.public_bytes_raw()},
    )
    revocation = SourceUseRevocation(
        grant_id=relation.source_use.grant_id,
        grant_event_sha256=relation.source_grant_sha256,
        holder=source.holder,
        rights_revision=2,
        reason="controlled_source_revoked",
        issued_at=datetime.now(UTC),
    )
    rights.revoke(
        SignedSourceUseRevocation(
            revocation=revocation,
            signature=source.holder_key.private_key.sign(revocation.signature_payload()).hex(),
        )
    )
    with pytest.raises(ValueError, match="legal_corpus_replay_mismatch"):
        read_legal_action_applicability(fresh, observed.result_ref, trust=trust)


def test_foundry_subject_membership_requires_exact_independent_ruling(tmp_path: Path) -> None:
    root = _root(tmp_path, "subject-ruling")
    store = FileSystemCAS(root / "cas")
    case = build_legal_action_fixture(store, tmp_path=root / "sources")
    corpus = read_legal_corpus_review(store, case.request.corpus_ref, trust=case.trust.corpus_trust)
    segment = next(part for part in corpus.segments if part.start <= _A < part.end)
    relation = next(row.relation for row in segment.rows if row.requirement_id == "notice_rule")
    assert relation is not None
    target = case.request.targets[0]
    proposed = LegalCorrespondenceRequest(
        lever_ref=target.step_id,
        lever_content_hash=str(target.policy_ref.artifact_id),
        norm_ref=relation.target.provision_id,
        norm_content_hash=str(relation.relation_ref.artifact_id),
        as_of=_A,
        proposal_producer_ref="test.candidate",
        proposal_content_hash="sha256:" + "d" * 64,
    )
    subject = LegalSubjectIdentity(
        namespace="test-district-subjects",
        namespace_version="1",
        subject_id="public_notice",
        valid_from=_A,
        valid_until=date(2026, 7, 12),
    )

    def spine(synthetic: bool) -> ArtifactRef:
        left = persist_legal_subject_membership_source(
            store,
            LegalSubjectMembershipSource(
                synthetic=synthetic,
                source_role="lever",
                producer_ref="test.policy.annotation_register",
                source_authority_ref=target.policy_ref,
                memberships=(
                    LegalSubjectMembership(
                        entity_ref=target.step_id,
                        entity_content_hash=str(target.policy_ref.artifact_id),
                        subject=subject,
                    ),
                ),
            ),
            inputs=[input_ref_from_artifact_ref(target.policy_ref, role="actual_policy_edition")],
        )
        right = persist_legal_subject_membership_source(
            store,
            LegalSubjectMembershipSource(
                synthetic=synthetic,
                source_role="norm",
                producer_ref="test.lex.annotation_register",
                source_authority_ref=relation.relation_ref,
                memberships=(
                    LegalSubjectMembership(
                        entity_ref=relation.target.provision_id,
                        entity_content_hash=str(relation.relation_ref.artifact_id),
                        subject=subject,
                    ),
                ),
            ),
            inputs=[
                input_ref_from_artifact_ref(relation.relation_ref, role="actual_source_relation")
            ],
        )
        return produce_legal_subject_spine(store, lever_source_ref=left, norm_source_ref=right)

    real_spine = spine(False)
    alternatives = {
        "with_ruling": (real_spine, proposed),
        "synthetic": (spine(True), proposed),
        "proposal_supplied": (
            real_spine,
            proposed.model_copy(
                update={
                    "proposal_producer_ref": "test.policy.annotation_register",
                }
            ),
        ),
        "wrong_time": (real_spine, proposed.model_copy(update={"as_of": _B})),
        "wrong_norm": (
            real_spine,
            proposed.model_copy(update={"norm_content_hash": "sha256:" + "e" * 64}),
        ),
        "no_source": (None, proposed),
    }
    outcomes = {}
    valid_comparison_ref = None
    for name, (source_ref, proposal) in alternatives.items():
        comparison = recognize_legal_correspondence(store, source_ref, proposal)
        comparison_ref = persist_legal_correspondence_result(store, comparison)
        native_read = read_legal_correspondence_result(FileSystemCAS(store.root), comparison_ref)
        assert native_read.current_authority_status == "blocked"
        if name == "with_ruling":
            valid_comparison_ref = comparison_ref
            assert native_read.status == "passed"
        rule_ref = case.reviewer.sign(
            store,
            persist_legal_action_rule(
                store,
                case.rule.model_copy(update={"correspondence_ref": comparison_ref}),
            ),
        )
        act_ref, _ = sign_fixture_act(
            store, case.issuer, case.act.model_copy(update={"rule_ref": rule_ref})
        )
        notice_ref = case.recipient.sign(
            store,
            persist_legal_notice_acknowledgement(
                store,
                case.notice.model_copy(update={"act_ref": act_ref}),
            ),
        )
        head, trust = case.publish(
            case.docket.model_copy(
                update={
                    "rule_refs": (rule_ref,),
                    "act_refs": (act_ref,),
                    "notice_refs": (notice_ref,),
                }
            )
        )
        request = _timed_request(case, head, _A, _clock(_A, 10))
        reviewed = _replay(store, request, trust)
        assert reviewed.actions[0].status == (
            "admissible" if name == "with_ruling" else "conditional"
        )
        outcomes[name] = {
            "foundry_status": native_read.status,
            "foundry_authority": native_read.current_authority_status,
            "scoped_legal_status": reviewed.actions[0].status,
            "reason": reviewed.actions[0].reason,
            "comparison_ref": comparison_ref.model_dump(mode="json"),
        }
        if name == "with_ruling":
            assert _run_cli(root, store, reviewed.result_ref, trust, "gyd05-fresh") == reviewed
            bare_head, bare_trust = case.publish(
                case.docket.model_copy(
                    update={
                        "rule_refs": (rule_ref,),
                        "act_refs": (),
                        "notice_refs": (),
                    }
                )
            )
            bare = _replay(store, _timed_request(case, bare_head, _A, _clock(_A, 10)), bare_trust)
            assert bare.actions[0].status == "conditional"
            assert bare.actions[0].reason == "competent_scoped_act_not_established"
            assert bare.actions[0].correspondence_ref == valid_comparison_ref
            outcomes["no_ruling"] = bare.actions[0].model_dump(mode="json")
    (root / "gyd05-source-and-ruling.json").write_text(json.dumps(outcomes, indent=2) + "\n")
