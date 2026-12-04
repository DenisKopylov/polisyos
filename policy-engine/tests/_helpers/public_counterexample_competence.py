"""Retain a controlled two-act legal transition for the public receipt integration."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from polisyos.core.artifacts import PutOptions, SchemaInfo
from polisyos.runtime.quality.legal_action_applicability import (
    LegalActionTarget,
    LegalActionTrust,
    LegalCompetenceAppointment,
    LegalCompetenceWindow,
    persist_legal_action_rule,
    persist_legal_competence_appointment,
    persist_legal_notice_acknowledgement,
)
from polisyos.runtime.quality.public_counterexample import (
    COUNTEREXAMPLE_LEGAL_PURPOSE,
    CounterexampleCompetenceScope,
    CounterexampleRecipient,
)

from .candidate_mechanism_registry import district_funding_action, district_funding_policy
from .legal_action_applicability import (
    LEGAL_OWNER,
    LEGAL_SCOPE,
    LocalSigner,
    build_legal_action_fixture,
    sign_fixture_act,
)

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.core.artifacts import ArtifactRef, FileSystemCAS

SECOND_OWNER = "test-regional-review-agency"
PUBLIC_LEGAL_MEASURE = "service_coverage"
PUBLIC_LEGAL_COHORT = "open_trial"
DISTRICT_ADDRESS = "https://district.example.test/objections"
REGIONAL_ADDRESS = "https://regional.example.test/objections"
_ZONE = ZoneInfo("Europe/Kyiv")


def retain_counterexample_policy(store: FileSystemCAS, *, profile: str = "1.0") -> ArtifactRef:
    """Store the selected trial policy without a fixture-only route resolution."""
    lever = district_funding_action(PUBLIC_LEGAL_MEASURE)
    policy = district_funding_policy("coverage_objection_trial", lever)
    return store.put_json(
        policy.model_dump(mode="json"),
        PutOptions(
            kind="ir.policy_spec",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.ir.PolicySpec", version=profile),
        ),
        return_selected_profile=True,
    )


@dataclass(frozen=True)
class CounterexampleCompetenceFixture:
    """The independent legal inputs and observable clock changes of one local receipt."""

    selection: CounterexampleCompetenceScope
    initial_trust: LegalActionTrust
    successor_trust: LegalActionTrust
    successor_known_at: datetime
    conflict_trust: LegalActionTrust
    conflict_known_at: datetime
    expiry_observed_at: datetime


def build_counterexample_competence_fixture(
    store: FileSystemCAS,
    path: Path,
    policy_ref: ArtifactRef,
    *,
    observed_at: datetime,
    cohort: str = PUBLIC_LEGAL_COHORT,
) -> CounterexampleCompetenceFixture:
    """Publish two individually qualified acts and a later distinguishing conflict."""
    first_day = observed_at.astimezone(_ZONE).date()
    transition = first_day + timedelta(days=1)
    expiry = transition + timedelta(days=1)
    target = LegalActionTarget(
        step_id=PUBLIC_LEGAL_MEASURE,
        policy_ref=policy_ref,
        requirement_id="notice_rule",
        scope=LEGAL_SCOPE.model_copy(
            update={"purpose": COUNTEREXAMPLE_LEGAL_PURPOSE, "population": cohort}
        ),
    )
    case = build_legal_action_fixture(
        store, targets=(target,), as_of=first_day, known_at=observed_at, tmp_path=path
    )
    first = case.rule.windows[0].model_copy(update={"until_on": transition})
    second = LegalCompetenceWindow(
        from_on=transition,
        until_on=expiry + timedelta(days=1),
        external_owner=SECOND_OWNER,
        requires_act=True,
        requires_notice=True,
        continuing_appointment_required=True,
        reason="the regional authority succeeds the district authority at the legal boundary",
    )
    rule_ref = case.reviewer.sign(
        store,
        persist_legal_action_rule(store, case.rule.model_copy(update={"windows": (first, second)})),
    )
    first_act, _ = sign_fixture_act(
        store, case.issuer, case.act.model_copy(update={"rule_ref": rule_ref})
    )
    first_notice = case.recipient.sign(
        store,
        persist_legal_notice_acknowledgement(
            store, case.notice.model_copy(update={"act_ref": first_act})
        ),
    )
    deputy = LocalSigner.make("test-regional-commissioner")
    appointment = case.registrar.sign(
        store,
        persist_legal_competence_appointment(
            store,
            LegalCompetenceAppointment(
                role="issuer",
                institution=SECOND_OWNER,
                holder=deputy.name,
                holder_public_key_pem=deputy.public_pem,
                scope=target.scope,
                action_ids=(target.step_id,),
                appointing_instrument_ref=case.instrument_ref,
                valid_from=transition,
                valid_until=expiry,
            ),
        ),
    )
    initial = case.docket.model_copy(
        update={
            "appointment_refs": (*case.docket.appointment_refs, appointment),
            "rule_refs": (rule_ref,),
            "act_refs": (first_act,),
            "notice_refs": (first_notice,),
        }
    )
    first_head, initial_trust = case.publish(initial)
    issued = datetime.combine(transition, time(8), UTC)
    second_act, next_terms = sign_fixture_act(
        store,
        deputy,
        case.act.model_copy(
            update={
                "rule_ref": rule_ref,
                "appointment_ref": appointment,
                "issued_at": issued,
                "effective_from": transition,
            }
        ),
    )
    second_notice = case.recipient.sign(
        store,
        persist_legal_notice_acknowledgement(
            store,
            case.notice.model_copy(
                update={"act_ref": second_act, "noticed_at": issued + timedelta(hours=1)}
            ),
        ),
    )
    successor = initial.model_copy(
        update={
            "previous_ref": first_head,
            "published_at": issued + timedelta(hours=2),
            "act_refs": (first_act, second_act),
            "notice_refs": (first_notice, second_notice),
        }
    )
    successor_head, successor_trust = case.publish(successor)
    successor_known_at = issued + timedelta(hours=3)
    refusal_time = issued + timedelta(hours=4)
    contrary_act, _ = sign_fixture_act(
        store,
        deputy,
        next_terms.model_copy(update={"operation": "deny", "issued_at": refusal_time}),
    )
    contrary_notice = case.recipient.sign(
        store,
        persist_legal_notice_acknowledgement(
            store,
            case.notice.model_copy(
                update={
                    "act_ref": contrary_act,
                    "noticed_at": refusal_time + timedelta(minutes=15),
                }
            ),
        ),
    )
    _, conflict_trust = case.publish(
        successor.model_copy(
            update={
                "previous_ref": successor_head,
                "published_at": refusal_time + timedelta(minutes=30),
                "act_refs": (*successor.act_refs, contrary_act),
                "notice_refs": (*successor.notice_refs, contrary_notice),
            }
        )
    )
    return CounterexampleCompetenceFixture(
        selection=CounterexampleCompetenceScope(
            corpus_ref=case.request.corpus_ref,
            target=target,
            time_zone=_ZONE.key,
            directory=(
                CounterexampleRecipient(institution=LEGAL_OWNER, address=DISTRICT_ADDRESS),
                CounterexampleRecipient(institution=SECOND_OWNER, address=REGIONAL_ADDRESS),
            ),
            disclose_route=True,
        ),
        initial_trust=initial_trust,
        successor_trust=successor_trust,
        successor_known_at=successor_known_at,
        conflict_trust=conflict_trust,
        conflict_known_at=refusal_time + timedelta(hours=1),
        expiry_observed_at=datetime.combine(expiry, time(0, 30), _ZONE).astimezone(UTC),
    )
