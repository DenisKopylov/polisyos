"""Build independent controlled parties for exact L08 legal reader tests."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

from polisyos.core.artifacts import (
    Ed25519Signer,
    FileSystemCAS,
    KeyPair,
    PutOptions,
    SchemaInfo,
)
from polisyos.lex import execute_legal_corpus_review, read_legal_corpus_review
from polisyos.runtime.quality.legal_action_applicability import (
    LegalActInstrument,
    LegalActionApplicabilityRequest,
    LegalActionDocket,
    LegalActionRule,
    LegalActionScope,
    LegalActionTarget,
    LegalActionTrust,
    LegalCompetenceAppointment,
    LegalCompetenceWindow,
    LegalInstitutionalAct,
    LegalNoticeAcknowledgement,
    execute_legal_action_applicability,
    persist_legal_act_instrument,
    persist_legal_action_docket,
    persist_legal_action_rule,
    persist_legal_competence_appointment,
    persist_legal_institutional_act,
    persist_legal_notice_acknowledgement,
)

from .candidate_mechanism_registry import district_funding_action, district_funding_policy
from .legal_corpus_review import make_legal_corpus_fixture

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.artifacts import ArtifactRef

    from .legal_corpus_review import LegalCorpusFixture

LEGAL_SCOPE = LegalActionScope(
    jurisdiction="TEST",
    territory="north",
    population="residents",
    purpose="legal-corpus-review",
    recipient="district-review-board",
    audience="local-review",
)
LEGAL_OWNER = "test-north-executive"
LEGAL_PROFILE = "v32-local-pdc-package-review-20261203"
LEGAL_AS_OF = date(2026, 7, 8)
LEGAL_KNOWN_AT = datetime(2026, 7, 8, 10, tzinfo=UTC)


@dataclass(frozen=True)
class LocalSigner:
    """One independent synthetic institution role and its detached signing key."""

    name: str
    keys: KeyPair

    @classmethod
    def make(cls, name: str) -> LocalSigner:
        """Generate an isolated key for this controlled signer's role."""
        return cls(name=name, keys=KeyPair.generate())

    @property
    def public_pem(self) -> str:
        """Expose only the verification key in trust inputs."""
        return self.keys.public_pem().decode()

    def sign(self, store: FileSystemCAS, ref: ArtifactRef) -> ArtifactRef:
        """Add a detached signature to the selected exact profile."""
        store.sign_artifact(ref, Ed25519Signer(self.keys.private_key), signer_identity=self.name)
        return ref


@dataclass(frozen=True)
class LegalActionFixture:
    """Reference-ready fixture with distinct controlled institutions and authority inputs."""

    store: FileSystemCAS
    ref: ArtifactRef
    request: LegalActionApplicabilityRequest
    trust: LegalActionTrust
    docket: LegalActionDocket
    registrar: LocalSigner
    issuer: LocalSigner
    recipient: LocalSigner
    reviewer: LocalSigner
    instrument_ref: ArtifactRef
    rule: LegalActionRule
    act: LegalInstitutionalAct
    notice: LegalNoticeAcknowledgement

    def publish(self, docket: LegalActionDocket) -> tuple[ArtifactRef, LegalActionTrust]:
        """Issue an independently signed next docket without replacing historical bytes."""
        ref = self.registrar.sign(self.store, persist_legal_action_docket(self.store, docket))
        return ref, self.trust.model_copy(update={"head_docket_ref": ref})


def fixture_instrument(store: FileSystemCAS, title: str) -> ArtifactRef:
    """Keep controlled appointment, delegation, and act records in the selected CAS."""
    return store.put_json(
        {"record": title, "issuer_profile": "controlled-institutional-corpus-v1"},
        PutOptions(
            kind="test.controlled_institutional_instrument",
            media_type="application/json",
            schema=SchemaInfo(name="test.ControlledInstitutionalInstrument", version="1.0"),
        ),
        return_selected_profile=True,
    )


def sign_fixture_act(
    store: FileSystemCAS, actor: LocalSigner, act: LegalInstitutionalAct
) -> tuple[ArtifactRef, LegalInstitutionalAct]:
    """Issue and bind the signed original record and separately submitted act."""
    terms = act.model_dump(exclude={"appointment_ref", "instrument_ref"})
    instrument = LegalActInstrument.model_validate(
        {
            **terms,
            "issuer": actor.name,
            "record_id": f"{actor.name}/{act.target.step_id}/{act.issued_at.isoformat()}",
        }
    )
    instrument_ref = actor.sign(store, persist_legal_act_instrument(store, instrument))
    selected = act.model_copy(update={"instrument_ref": instrument_ref})
    return actor.sign(store, persist_legal_institutional_act(store, selected)), selected


def _default_target(store: FileSystemCAS, scope: LegalActionScope) -> LegalActionTarget:
    policy = district_funding_policy("notice_package_v1", district_funding_action("publish_notice"))
    ref = store.put_json(
        policy.model_dump(mode="json"),
        PutOptions(
            kind="ir.policy_spec",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.PolicySpec", version="1.0"),
        ),
        return_selected_profile=True,
    )
    return LegalActionTarget(
        step_id="publish_notice",
        policy_ref=ref,
        requirement_id="notice_rule",
        scope=scope,
    )


def build_legal_action_fixture(
    store: FileSystemCAS,
    *,
    targets: tuple[LegalActionTarget, ...] | None = None,
    as_of: date | None = None,
    known_at: datetime | None = None,
    blocked_steps: tuple[str, ...] = (),
    tmp_path: Path | None = None,
    corpus: LegalCorpusFixture | None = None,
) -> LegalActionFixture:
    """Produce one reusable signed exact applicability result for selected actions."""
    as_of = LEGAL_AS_OF if as_of is None else as_of
    known_at = LEGAL_KNOWN_AT if known_at is None else known_at
    if tmp_path is None:
        tmp_path = store.root / "legal-policy-controlled-sources"
    tmp_path.mkdir(parents=True, exist_ok=True)
    known_day = known_at.date()
    source_start = min(as_of, known_day) - timedelta(days=2)
    population = targets[0].scope.population if targets else LEGAL_SCOPE.population
    if corpus is None:
        corpus = make_legal_corpus_fixture(
            tmp_path,
            store=store,
            start=source_start,
            population=population,
            purpose=targets[0].scope.purpose if targets else LEGAL_SCOPE.purpose,
        )
    corpus_request = corpus.request.model_copy(update={"knowledge_cutoff": known_at})
    corpus_ref = execute_legal_corpus_review(store, corpus_request, trust=corpus.trust)
    corpus_read = read_legal_corpus_review(store, corpus_ref, trust=corpus.trust)
    rows = next(part.rows for part in corpus_read.segments if part.start <= as_of < part.end)
    selected_relations = {row.requirement_id: row.relation for row in rows}
    if targets is None:
        targets = (_default_target(store, LEGAL_SCOPE),)

    registrar = LocalSigner.make("test-independent-registrar")
    reviewer = LocalSigner.make("test-provision-reviewer")
    issuer = LocalSigner.make("test-first-commissioner")
    recipient = LocalSigner.make("test-notice-secretary")
    appointment_refs = []
    rule_refs = []
    act_refs = []
    notice_refs = []
    instrument_ref = fixture_instrument(store, "appointment and delegation source")
    published_at = known_at - timedelta(minutes=15)
    issued_at = published_at - timedelta(hours=1)
    valid_from = min(as_of, issued_at.date()) - timedelta(days=2)
    valid_until = max(as_of, known_day) + timedelta(days=10)
    review_time = issued_at - timedelta(hours=1)

    def appoint(
        role: str, party: LocalSigner, owner: str, target: LegalActionTarget
    ) -> ArtifactRef:
        value = LegalCompetenceAppointment.model_validate(
            {
                "role": role,
                "institution": owner,
                "holder": party.name,
                "holder_public_key_pem": party.public_pem,
                "scope": target.scope,
                "action_ids": (target.step_id,),
                "appointing_instrument_ref": instrument_ref,
                "valid_from": valid_from,
                "valid_until": valid_until,
            }
        )
        ref = persist_legal_competence_appointment(store, value)
        if ref not in appointment_refs:
            appointment_refs.append(registrar.sign(store, ref))
        return ref

    records = []
    for target in targets:
        relation = selected_relations.get(target.requirement_id)
        if relation is None or relation.effective_from is None:
            continue
        reviewer_ref = appoint("provision_reviewer", reviewer, "test-review-panel", target)
        issuer_ref = appoint("issuer", issuer, LEGAL_OWNER, target)
        recipient_ref = appoint("recipient", recipient, target.scope.recipient, target)
        rule = LegalActionRule(
            target=target,
            relation_ref=relation.relation_ref,
            review_appointment_ref=reviewer_ref,
            reviewed_at=review_time,
            rule_version="controlled-local-interpretation-v1",
            commencement_on=relation.effective_from,
            windows=(
                LegalCompetenceWindow(
                    from_on=relation.effective_from,
                    until_on=valid_until,
                    external_owner=LEGAL_OWNER,
                    requires_act=True,
                    requires_notice=True,
                    reason="controlled local notice rule",
                    continuing_appointment_required=True,
                ),
            ),
        )
        rule_ref = reviewer.sign(store, persist_legal_action_rule(store, rule))
        rule_refs.append(rule_ref)
        act = LegalInstitutionalAct(
            target=target,
            rule_ref=rule_ref,
            appointment_ref=issuer_ref,
            instrument_ref=instrument_ref,
            operation="allow",
            issued_at=issued_at,
            effective_from=max(as_of, issued_at.date()),
            effective_until=valid_until,
        )
        selected_act, act = sign_fixture_act(store, issuer, act)
        notice = LegalNoticeAcknowledgement(
            act_ref=selected_act,
            target=target,
            appointment_ref=recipient_ref,
            noticed_at=issued_at + timedelta(minutes=30),
        )
        if target.step_id not in blocked_steps:
            act_refs.append(selected_act)
            notice_refs.append(
                recipient.sign(store, persist_legal_notice_acknowledgement(store, notice))
            )
        records.append((rule, act, notice))
    if not records:
        raise ValueError("controlled_legal_fixture_requires_a_selected_corpus_requirement")
    docket = LegalActionDocket(
        profile=LEGAL_PROFILE,
        published_at=published_at,
        appointment_refs=tuple(appointment_refs),
        rule_refs=tuple(rule_refs),
        act_refs=tuple(act_refs),
        notice_refs=tuple(notice_refs),
    )
    docket_ref = registrar.sign(store, persist_legal_action_docket(store, docket))
    trust = LegalActionTrust(
        profile=LEGAL_PROFILE,
        corpus_trust=corpus.trust,
        registrar=registrar.name,
        registrar_public_key_pem=registrar.public_pem,
        head_docket_ref=docket_ref,
    )
    request = LegalActionApplicabilityRequest(
        corpus_ref=corpus_ref,
        docket_ref=docket_ref,
        as_of=as_of,
        known_at=known_at,
        targets=targets,
    )
    ref = execute_legal_action_applicability(store, request, trust=trust)
    rule, act, notice = records[0]
    return LegalActionFixture(
        store,
        ref,
        request,
        trust,
        docket,
        registrar,
        issuer,
        recipient,
        reviewer,
        instrument_ref,
        rule,
        act,
        notice,
    )
