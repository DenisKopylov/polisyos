"""Native source evidence, separate reviews, scoped claims and historical replay."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from pydantic import ValidationError

from polisyos.core.artifacts import ArtifactRef, FileSystemCAS, load_core_json_artifact
from polisyos.core.artifacts.signing import Ed25519Signer, Ed25519Verifier
from polisyos.core.security import (
    AccessScope,
    CellRegistry,
    CellSpec,
    CellTier,
    PIIAccessLevel,
    PolicyOSRole,
    TenantSpec,
)
from polisyos.fabric.docs.library import (
    DocumentRepresentation,
    DocumentSpan,
    DocumentTransport,
    document_representation_sha256,
    persist_http_document,
)
from polisyos.fabric.docs.types import DocSourceSpec
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SignedSourceUseRevocation,
    SourceAccessRefusal,
    SourceDateWindow,
    SourceHolder,
    SourceRecipient,
    SourceRightsJournal,
    SourceUseGrant,
    SourceUseRequest,
    SourceUseRevocation,
)
from polisyos.ir.loading.citations import AnchorKind, FragmentLocator
from polisyos.runtime.http.app import create_runtime_api_app
from polisyos.runtime.http.routes import source_claims as source_claim_routes
from polisyos.runtime.http.routes.source_claims import (
    SourceClaimReadProfile,
    SourceClaimReadSelection,
)
from polisyos.scientist.evidence.claims.ledger import _load_claim_ledger
from polisyos.scientist.evidence.claims.models import (
    ClaimPublishability,
    ClaimSupportStatus,
    ClaimType,
    ClaimUse,
)
from polisyos.scientist.evidence.claims.source_semantics import (
    CausalEstimate,
    ExpressedPreference,
    FactualMeasure,
    LegalApplicability,
    ParticipationOccurrence,
    SourceClaimCandidate,
    SourceClaimReview,
    SourceClaimReviewAppointment,
    SourceClaimTarget,
    persist_source_claim_candidate,
    persist_source_claim_conflict_projection,
    persist_source_claim_projection,
    persist_source_claim_review,
    read_scoped_source_claim,
    read_source_claim,
)
from tests.unit.runtime.http.test_runtime_api_authz import (
    _AllowOPA,
    _claims,
    _fixture_bearer,
    _IdentityProvider,
)

_WINDOW = SourceDateWindow(start=date(2025, 1, 1), end=date(2025, 12, 31))
_FACT = FactualMeasure(
    measure="meter installations",
    population="low-rise homes",
    observation_window=_WINDOW,
    numerator=38,
    denominator=200,
    unit="households",
    direction="level",
    applicability="municipal census",
)
_EFFECT = CausalEstimate(
    study_design="randomized assignment",
    identification="identified_within_study",
    intervention="retrofit",
    comparison="wait-list",
    measure="adoption",
    population="rural homes",
    observation_window=_WINDOW,
    horizon_days=90,
    denominator=400,
    value="6",
    unit="percentage points",
    direction="increase",
    applicability="winter protocol",
)
_LAW = LegalApplicability(
    instrument="ordinance-7",
    jurisdiction="test-city",
    effective_window=_WINDOW,
    included_group="міські домогосподарства",
    excluded_group="садові будинки",
    consequence="право на компенсацію",
)
_PARTICIPATION = ParticipationOccurrence(
    occurrence_id="hearing-27",
    occurred_on=date(2025, 5, 4),
    participant_id="Олена Бондар",
    capacity="учасниця консультації",
    statement="потребує доступного монтажу",
)
_FACT_TEXT = "2025 municipal census: 38 of 200 low-rise homes installed meters."
_EFFECT_TEXT = (
    "DOI example/trial, randomized 400 rural homes, retrofit compared with wait-list: "
    "6 percentage points increase in adoption at 90 days under the 2025 winter protocol."
)
_NEARBY_TEXT = (
    "DOI example/trial, randomized 800 urban shops, retrofit compared with wait-list: "
    "adoption did not increase at 90 days under the 2025 winter protocol."
)
_LAW_TEXT = (
    "Постанова 7 міста, 2025 рік: міські домогосподарства мають право на компенсацію, "
    "крім садових будинків."
)
_PARTICIPATION_TEXT = (
    "Консультація 27: учасниця Олена Бондар повідомила, що потребує доступного монтажу."
)


@pytest.mark.parametrize(
    ("effect", "effect_text", "nearby_text", "other_population"),
    [
        pytest.param(_EFFECT, _EFFECT_TEXT, _NEARBY_TEXT, "urban shops", id="retrofit"),
        pytest.param(
            CausalEstimate(
                study_design="randomized assignment",
                identification="identified_within_study",
                intervention="50% public transport fare discount",
                comparison="standard fare",
                measure="share of residents using public transport monthly",
                population="1000 Riverton residents",
                observation_window=_WINDOW,
                horizon_days=90,
                denominator=1000,
                value="6",
                unit="percentage points",
                direction="increase",
                applicability="Riverton pilot",
            ),
            "2025 Riverton pilot, randomized 1000 Riverton residents, 50% public transport fare "
            "discount versus standard fare, share of residents using public transport monthly increased "
            "by 6 percentage points at 90 days.",
            "2025 Riverton pilot, randomized 800 visitors, 50% public transport fare discount "
            "versus standard fare, no change in share of residents using public transport monthly at 90 days.",
            "visitors",
            id="transit",
        ),
    ],
)
def test_native_source_claims_and_current_withdrawal(
    tmp_path,
    monkeypatch,
    effect: CausalEstimate,
    effect_text: str,
    nearby_text: str,
    other_population: str,
) -> None:
    now = datetime.now(UTC)
    cas_root = tmp_path / "cas"
    store = FileSystemCAS(cas_root)
    tenant_id = "d7cb6a1c-5a36-4d3d-8da7-4ba22149b967"
    cell = CellSpec(tier=CellTier.SHARED, region="us-gov-west-1", max_tenants=20)
    cells = CellRegistry()
    cells.register_cell(cell)
    cells.register_tenant(
        TenantSpec(tenant_id=tenant_id, name="bounded-claims", region=cell.region), cell.cell_id
    )
    provider = _IdentityProvider(claims_by_token={})
    bearer = _fixture_bearer("local-source-claims")
    identity = _claims(
        tenant_id=tenant_id,
        cell_id=cell.cell_id,
        jti="local-source-claims",
        roles=frozenset({PolicyOSRole.ADMIN}),
    )
    provider.put_claim(bearer, identity)
    second_bearer = _fixture_bearer("local-source-claims-other")
    provider.put_claim(second_bearer, identity.model_copy(update={"sub": "other-reader"}))
    headers = {"Authorization": f"Bearer {bearer}", "X-Tenant-ID": tenant_id}
    recipient = SourceRecipient(tenant_id=tenant_id, cell_id=cell.cell_id, subject=identity.sub)
    scope = AccessScope(
        tenant_id=recipient.tenant_id,
        cell_id=recipient.cell_id,
        principal_type="user",
        user_sub=recipient.subject,
        roles=frozenset({PolicyOSRole.VIEWER}),
        max_pii_tier=PIIAccessLevel.LOW,
        mfa_verified=True,
    )
    holder_roles = {
        role: role for role in ("factual", "causal", "legal", "participation", "preference")
    }
    holder_roles["causal-independent"] = "causal"
    source_keys = {
        SourceHolder(
            issuer_id=f"origin-{holder_id}", tenant_id="publisher", cell_id="source"
        ): Ed25519PrivateKey.generate()
        for holder_id in holder_roles
    }
    rights = SourceRightsJournal(
        tmp_path / "rights.sqlite3",
        holder_keys={
            holder: key.public_key().public_bytes_raw() for holder, key in source_keys.items()
        },
    )
    verifier = Ed25519Verifier()
    appointments = []
    signers = {}
    for holder in source_keys:
        holder_id = holder.issuer_id.removeprefix("origin-")
        role = holder_roles[holder_id]
        reviewer = f"reviewer-{holder_id}"
        key = Ed25519PrivateKey.generate()
        signers[holder_id] = Ed25519Signer(key)
        verifier.add_trusted_key(key.public_key(), identity=reviewer)
        appointments.append(
            SourceClaimReviewAppointment(
                tenant_id=scope.tenant_id,
                cell_id=scope.cell_id,
                holder_issuer_id=holder.issuer_id,
                reviewer_id=reviewer,
                role=role,
                purpose="bounded-research",
                audience="internal",
                valid_until=now + timedelta(days=1),
            )
        )
    grants = {}

    def produce(
        slug,
        text,
        source_type,
        assertion,
        observed,
        *,
        verdict="support",
        source_holder_id=None,
    ):
        holder_id = source_holder_id or assertion.role
        holder = next(item for item in source_keys if item.issuer_id == f"origin-{holder_id}")
        url = f"https://custody.example/{slug}"
        data = f"<article><p>{text}</p></article>".encode()
        document = persist_http_document(
            cas=store,
            fact_log_root=tmp_path / "facts",
            source=DocSourceSpec(
                canonical_url=url,
                retrieved_at=now,
                license="bounded test publication",
                source_type=source_type,
                publisher=holder.issuer_id,
            ),
            mime="text/html",
            raw_bytes=data,
            transport=DocumentTransport(
                requested_url=url,
                final_url=url,
                redirect_chain=(),
                status_code=200,
                content_type="text/html",
                retrieved_at=now,
                byte_size=len(data),
                max_bytes=10000,
            ),
            attempt=slug,
        )
        request = SourceUseRequest(
            grant_id=slug,
            source_id=document.representation.doc_source_id,
            source_sha256=document_representation_sha256(document.representation_ref),
            purpose="bounded-research",
            audience="internal",
            window=_WINDOW,
        )
        grant = SourceUseGrant(
            **request.model_dump(mode="python"),
            holder=holder,
            recipient=recipient,
            effects=("read", "derive", "release", "store"),
            rights_revision=1,
            legal_profile="local-research",
            storage_profile="pinned-source",
            issued_at=now - timedelta(hours=2),
            effective_at=now - timedelta(hours=1),
            expires_at=now + timedelta(days=1),
        )
        key = source_keys[holder]
        grant_id = rights.issue(
            SignedSourceUseGrant(grant=grant, signature=key.sign(grant.signature_payload()).hex())
        )
        grants[slug] = (grant, grant_id, key)
        normalized = load_core_json_artifact(store, document.representation.normalized_ref)["text"]
        start = normalized.index(text)
        span = DocumentSpan(
            quote=text,
            locator=FragmentLocator(
                anchor_kind=AnchorKind.PARAGRAPH,
                offset_start=start,
                offset_end=start + len(text),
            ),
        )
        candidate_ref = persist_source_claim_candidate(
            store,
            SourceClaimCandidate(
                claim_id=slug,
                run_id="local-claim-acceptance",
                revision=1,
                assertion=assertion,
                representation_ref=document.representation_ref,
                source_request=request,
                span=span,
            ),
            rights=rights,
            scope=scope,
        )
        review_ref = None
        if verdict is not None:
            review_ref = persist_source_claim_review(
                store,
                SourceClaimReview(
                    candidate_ref=candidate_ref,
                    reviewer_id=f"reviewer-{holder_id}",
                    verdict=verdict,
                    observed=observed,
                ),
                signer=signers[holder_id],
                rights=rights,
                scope=scope,
            )
        return candidate_ref, review_ref

    factual = produce("census", _FACT_TEXT, "official_statistics", _FACT, _FACT)
    factual_candidate = SourceClaimCandidate.model_validate(
        load_core_json_artifact(store, factual[0])
    )
    shifted_quote = factual_candidate.span.model_copy(
        update={"quote": factual_candidate.span.quote + " paraphrase"}
    )
    with pytest.raises(SourceAccessRefusal, match="document_quote_mismatch"):
        persist_source_claim_candidate(
            store,
            factual_candidate.model_copy(
                update={"claim_id": "census-with-unanchored-paraphrase", "span": shifted_quote}
            ),
            rights=rights,
            scope=scope,
        )

    causal = produce("trial", effect_text, "peer_reviewed_study", effect, effect)
    opposing_effect = effect.model_copy(update={"value": "0", "direction": "none"})
    opposing_text = (
        "2025 independent randomized trial of 400 rural homes, retrofit versus wait-list: "
        "no change in adoption at 90 days under the same winter protocol."
    )
    opposing = produce(
        "independent-trial",
        opposing_text,
        "peer_reviewed_study",
        opposing_effect,
        opposing_effect,
        source_holder_id="causal-independent",
    )
    matching = produce(
        "matching-trial",
        "A separate report estimates the same adoption increase for the same rural homes and window.",
        "peer_reviewed_study",
        effect,
        effect,
        source_holder_id="causal-independent",
    )
    scope_effect = effect.model_copy(
        update={
            "population": other_population,
            "denominator": 800,
            "value": "0",
            "direction": "none",
        }
    )
    scope_mismatch = produce(
        "other-population-trial",
        "A separate randomized study found no change for the other population.",
        "peer_reviewed_study",
        scope_effect,
        scope_effect,
        source_holder_id="causal-independent",
    )
    method_effect = effect.model_copy(
        update={"study_design": "matched cohort study", "value": "0", "direction": "none"}
    )
    method_divergence = produce(
        "method-divergence-trial",
        "A matched cohort study found no change for the same rural homes and window.",
        "peer_reviewed_study",
        method_effect,
        method_effect,
        source_holder_id="causal-independent",
    )
    unit_effect = effect.model_copy(update={"unit": "percent"})
    unit_mismatch = produce(
        "unit-mismatch-trial",
        "A separate trial reports the same numeric effect in percent.",
        "peer_reviewed_study",
        unit_effect,
        unit_effect,
        source_holder_id="causal-independent",
    )
    law = produce("ordinance", _LAW_TEXT, "statute", _LAW, _LAW)
    participation = produce(
        "hearing", _PARTICIPATION_TEXT, "participation_record", _PARTICIPATION, _PARTICIPATION
    )
    adjacent = produce(
        "nearby-study",
        nearby_text,
        "peer_reviewed_study",
        effect,
        effect.model_copy(
            update={
                "population": other_population,
                "denominator": 800,
                "value": "0",
                "direction": "none",
            }
        ),
    )
    wrong_subject_same_quote = produce(
        "trial-wrong-subject-same-quote",
        effect_text,
        "peer_reviewed_study",
        effect.model_copy(update={"population": other_population}),
        effect,
        verdict="refute",
    )
    unreviewed = produce("law-unreviewed", _LAW_TEXT, "statute", _LAW, _LAW, verdict=None)
    signed_unknown = produce("law-unclear", _LAW_TEXT, "statute", _LAW, None, verdict="unknown")
    anonymous = _PARTICIPATION.model_copy(update={"participant_id": None})
    anonymous_text = (
        "Консультація 27: анонімна учасниця повідомила, що потребує доступного монтажу."
    )
    anonymous_hearing = produce(
        "anonymous-hearing", anonymous_text, "participation_record", anonymous, anonymous
    )
    preference = ExpressedPreference(
        occurrence_id="anonymous-preference",
        occurred_on=date(2025, 5, 4),
        respondent_id=None,
        preferred_option="accessible retrofit",
        alternative_option="unchanged access",
    )
    preference_text = "Anonymous response: prefer accessible retrofit to unchanged access."
    anonymous_preference = produce(
        "anonymous-preference", preference_text, "preference_record", preference, preference
    )
    open_ordinance = _LAW.model_copy(update={"excluded_group": None})
    open_ordinance_text = (
        "Постанова 7 міста, 2025 рік: усі міські домогосподарства мають право на компенсацію."  # noqa: RUF001
    )
    open_law = produce(
        "open-ordinance", open_ordinance_text, "statute", open_ordinance, open_ordinance
    )

    # Reproduce the original writer's exact profile without changing the persisted refs.
    put_json = store.put_json

    def legacy_claim_put_json(obj, opts, canon_spec=None, *, return_selected_profile=False):
        if opts.kind in ("scientist.source_claim_candidate", "scientist.source_claim_review"):
            canon_spec = None
        return put_json(
            obj, opts, canon_spec=canon_spec, return_selected_profile=return_selected_profile
        )

    with monkeypatch.context() as legacy:
        legacy.setattr(store, "put_json", legacy_claim_put_json)
        old_hearing = produce(
            "old-hearing", anonymous_text, "participation_record", anonymous, anonymous
        )
        old_preference = produce(
            "old-preference", preference_text, "preference_record", preference, preference
        )
        old_unknown = produce("old-unknown", _LAW_TEXT, "statute", _LAW, None, verdict="unknown")
        old_open_ordinance = produce(
            "old-open-ordinance", open_ordinance_text, "statute", open_ordinance, None, verdict=None
        )

    opts = {"rights": rights, "scope": scope, "verifier": verifier, "appointments": appointments}
    reopened = FileSystemCAS(cas_root)

    def read(item):
        return read_source_claim(reopened, item[0], review_ref=item[1], **opts)

    factual_record, causal_record, legal_record = (read(item) for item in (factual, causal, law))
    opposing_record = read(opposing)
    assert [record.claim_type for record in (factual_record, causal_record, legal_record)] == [
        ClaimType.FACTUAL,
        ClaimType.CAUSAL,
        ClaimType.LEGAL,
    ]
    assert all(
        record.publishability is ClaimPublishability.INTERNAL_ONLY
        and record.support_status is ClaimSupportStatus.SUPPORTED
        for record in (factual_record, causal_record, legal_record)
    )
    assert read(participation).claim_use is ClaimUse.PARTICIPATION_CONTEXT
    assert read(unreviewed).support_status is ClaimSupportStatus.NOT_EVALUABLE
    for current, old, field_name in (
        (anonymous_hearing, old_hearing, "participant_id"),
        (anonymous_preference, old_preference, "respondent_id"),
    ):
        assert load_core_json_artifact(reopened, current[0])["assertion"][field_name] is None
        assert load_core_json_artifact(reopened, current[1])["observed"][field_name] is None
        assert field_name not in load_core_json_artifact(reopened, old[0])["assertion"]
        assert field_name not in load_core_json_artifact(reopened, old[1])["observed"]
        for pair in (current, old):
            observed_record = read(pair)
            assert observed_record.claim_use is ClaimUse.PARTICIPATION_CONTEXT
            assert observed_record.support_status is ClaimSupportStatus.SUPPORTED
            assert observed_record.metadata["applied_source_semantics"][field_name] is None
    assert load_core_json_artifact(reopened, signed_unknown[1])["observed"] is None
    assert "observed" not in load_core_json_artifact(reopened, old_unknown[1])
    for pair in (signed_unknown, old_unknown):
        observed_record = read(pair)
        assert observed_record.support_status is ClaimSupportStatus.NOT_EVALUABLE
        assert "source_claim_observed_semantics_unknown" in observed_record.blocked_reasons
    assert load_core_json_artifact(reopened, open_law[0])["assertion"]["excluded_group"] is None
    assert load_core_json_artifact(reopened, open_law[1])["observed"]["excluded_group"] is None
    with pytest.raises(ValidationError, match="excluded_group"):
        read(old_open_ordinance)
    assert opposing_record.support_status is ClaimSupportStatus.SUPPORTED
    assert read(adjacent).support_status is ClaimSupportStatus.REFUTED
    assert read(wrong_subject_same_quote).support_status is ClaimSupportStatus.REFUTED
    assert read((adjacent[0], causal[1])).support_status is ClaimSupportStatus.NOT_EVALUABLE
    assert read((factual[0], law[1])).support_status is ClaimSupportStatus.NOT_EVALUABLE

    def result(item, target):
        return read_scoped_source_claim(
            reopened, item[0], review_ref=item[1], target=target, **opts
        )

    as_of = date(2025, 6, 1)
    census = SourceClaimTarget(
        group="low-rise homes",
        as_of=as_of,
        measure="meter installations",
        applicability="municipal census",
    )
    trial = SourceClaimTarget(
        group=effect.population,
        as_of=as_of,
        measure=effect.measure,
        applicability=effect.applicability,
        horizon_days=90,
        intervention=effect.intervention,
        comparison=effect.comparison,
    )

    def conflict_projection(primary, opposing, *, prior_ledger_ref=None):
        return persist_source_claim_conflict_projection(
            reopened,
            primary[0],
            primary_review_ref=primary[1],
            opposing_candidate_ref=opposing[0],
            opposing_review_ref=opposing[1],
            target=trial,
            prior_ledger_ref=prior_ledger_ref,
            **opts,
        )

    repeated_ref = conflict_projection(causal, causal)
    repeated_claim = _load_claim_ledger(reopened, repeated_ref).claims[0]
    assert repeated_claim.metadata["source_conflict_assessment"]["comparison"] == (
        "same_source_repetition"
    )
    assert repeated_claim.support_status is ClaimSupportStatus.SUPPORTED
    assert not repeated_claim.counterevidence_refs
    assert repeated_claim.metadata["source_conflict_assessment"]["record_ref"] is None

    matching_ref = conflict_projection(causal, matching)
    matching_claim = _load_claim_ledger(reopened, matching_ref).claims[0]
    assert matching_claim.metadata["source_conflict_assessment"]["comparison"] == (
        "matching_result_without_independence"
    )
    assert matching_claim.support_status is ClaimSupportStatus.SUPPORTED
    assert not matching_claim.counterevidence_refs
    assert matching_claim.metadata["source_conflict_assessment"]["effective_independence"] == (
        "not_reconciled"
    )

    scope_ref = conflict_projection(causal, scope_mismatch)
    scope_claim = _load_claim_ledger(reopened, scope_ref).claims[0]
    scope_assessment = scope_claim.metadata["source_conflict_assessment"]
    assert scope_assessment["comparison"] == "scope_mismatch"
    assert scope_claim.support_status is ClaimSupportStatus.SUPPORTED
    assert not scope_claim.counterevidence_refs
    scope_record = load_core_json_artifact(
        reopened, ArtifactRef.model_validate(scope_assessment["record_ref"])
    )
    assert scope_record["conflict_type"] == "scope"
    assert scope_record["claim_registry_effect"] == "add_conflict_ref"

    method_ref = conflict_projection(causal, method_divergence)
    method_claim = _load_claim_ledger(reopened, method_ref).claims[0]
    method_assessment = method_claim.metadata["source_conflict_assessment"]
    assert method_assessment["comparison"] == "methodological_divergence"
    assert method_claim.support_status is ClaimSupportStatus.CONTESTED
    assert method_claim.publishability is ClaimPublishability.REVIEW_REQUIRED
    method_record = load_core_json_artifact(
        reopened, ArtifactRef.model_validate(method_assessment["record_ref"])
    )
    assert method_record["conflict_type"] == "methodological"
    assert method_record["resolution_route"] == "method_arbitration"

    unit_ref = conflict_projection(causal, unit_mismatch)
    unit_claim = _load_claim_ledger(reopened, unit_ref).claims[0]
    unit_assessment = unit_claim.metadata["source_conflict_assessment"]
    assert unit_assessment["comparison"] == "unit_mismatch"
    assert unit_claim.support_status is ClaimSupportStatus.SUPPORTED
    assert not unit_claim.counterevidence_refs
    unit_record = load_core_json_artifact(
        reopened, ArtifactRef.model_validate(unit_assessment["record_ref"])
    )
    assert unit_record["conflict_type"] == "methodological"
    assert unit_record["claim_registry_effect"] == "add_conflict_ref"

    contested_ref = conflict_projection(causal, opposing)
    contested_bytes = reopened.get_bytes(contested_ref)
    contested_claim = _load_claim_ledger(reopened, contested_ref).claims[0]
    contested_assessment = contested_claim.metadata["source_conflict_assessment"]
    assert contested_claim.support_status is ClaimSupportStatus.CONTESTED
    assert contested_claim.publishability is ClaimPublishability.REVIEW_REQUIRED
    assert causal_record.evidence_refs[0] in contested_claim.evidence_refs
    assert opposing[0] not in contested_claim.evidence_refs
    assert opposing_record.reviewer_refs[0] in contested_claim.counterevidence_refs
    assert contested_assessment["comparison"] == "empirical_result_divergence"
    conflict_record_ref = ArtifactRef.model_validate(contested_assessment["record_ref"])
    conflict_index_ref = ArtifactRef.model_validate(contested_assessment["index_ref"])
    conflict_record = load_core_json_artifact(reopened, conflict_record_ref)
    conflict_index = load_core_json_artifact(reopened, conflict_index_ref)
    conflict_record_bytes = reopened.get_bytes(conflict_record_ref)
    conflict_index_bytes = reopened.get_bytes(conflict_index_ref)
    assert conflict_record["conflict_type"] == "empirical"
    assert conflict_record["support_count_effect"] == "not_supporting_evidence"
    assert conflict_record["claim_registry_effect"] == "add_conflict_ref_and_counterevidence"
    assert conflict_record["metadata"]["primary"]["observation_window"] == _WINDOW.model_dump(
        mode="json"
    )
    assert conflict_record["metadata"]["primary"]["population"] == effect.population
    assert conflict_record["metadata"]["primary"]["unit"] == effect.unit
    assert conflict_record["metadata"]["primary"]["study_design"] == effect.study_design
    assert conflict_record["metadata"]["effective_independence"] == "not_reconciled"
    assert conflict_index["conflict_refs_by_claim"]["trial"] == [conflict_record["conflict_id"]]
    assert conflict_index["conflict_refs_by_claim"]["independent-trial"] == [
        conflict_record["conflict_id"]
    ]

    ordinance = SourceClaimTarget(
        group="міські домогосподарства",
        as_of=as_of,
        jurisdiction="test-city",
        is_member_of_excluded_group=False,
    )
    assert result(factual, census).denominator == 200
    assert result(causal, trial) == effect
    assert result(opposing, trial) == opposing_effect
    assert grants["trial"][0].holder.issuer_id != grants["independent-trial"][0].holder.issuer_id
    assert causal[0].artifact_id != opposing[0].artifact_id
    # Both persisted source claims cover the same scope and disagree on the measured result.
    # A candidate with exact source bytes and no appointed review has no usable effect.
    unreviewed_effect = read((causal[0], None))
    assert unreviewed_effect.support_status is ClaimSupportStatus.NOT_EVALUABLE
    assert result((causal[0], None), trial) is None
    wrong_group = trial.model_copy(update={"group": other_population})
    wrong_date = trial.model_copy(update={"as_of": date(2026, 1, 1)})
    other_group_result = result(causal, wrong_group)
    expired_result = result(causal, wrong_date)
    assert other_group_result is None
    assert expired_result is None
    assert result(causal, trial.model_copy(update={"horizon_days": 180})) is None
    assert result(causal, trial.model_copy(update={"intervention": "replacement"})) is None
    assert result(adjacent, trial) is None
    assert result(wrong_subject_same_quote, trial) is None
    assert result(law, ordinance).consequence == _LAW.consequence
    assert result(law, ordinance.model_copy(update={"group": "садові будинки"})) is None
    assert result(law, ordinance.model_copy(update={"is_member_of_excluded_group": True})) is None
    assert result(law, ordinance.model_copy(update={"is_member_of_excluded_group": None})) is None
    assert (
        result(open_law, ordinance.model_copy(update={"is_member_of_excluded_group": None}))
        == open_ordinance
    )
    assert result(participation, trial) is None
    anonymous_ledger = persist_source_claim_projection(
        reopened, anonymous_hearing[0], review_ref=anonymous_hearing[1], **opts
    )
    assert (
        _load_claim_ledger(reopened, anonymous_ledger)
        .claims[0]
        .metadata["applied_source_semantics"]["participant_id"]
        is None
    )

    historical_ref = persist_source_claim_projection(
        reopened, causal[0], review_ref=causal[1], **opts
    )
    historical_bytes = reopened.get_bytes(historical_ref)
    opposing_historical_ref = persist_source_claim_projection(
        reopened, opposing[0], review_ref=opposing[1], **opts
    )
    opposing_historical_bytes = reopened.get_bytes(opposing_historical_ref)
    assert _load_claim_ledger(reopened, historical_ref).claims[0] == causal_record
    assert _load_claim_ledger(reopened, opposing_historical_ref).claims[0] == opposing_record
    profile = SourceClaimReadProfile(
        store=reopened,
        rights=rights,
        verifier=verifier,
        appointments=tuple(appointments),
        selections=(
            *(
                SourceClaimReadSelection(
                    tenant_id=recipient.tenant_id,
                    cell_id=recipient.cell_id,
                    subject=recipient.subject,
                    claim_id=claim_id,
                    candidate_ref=pair[0],
                    review_ref=pair[1],
                    target=target,
                    historical_ledger_ref=previous,
                )
                for claim_id, pair, target, previous in (
                    ("trial", causal, trial, historical_ref),
                    ("independent-trial", opposing, trial, opposing_historical_ref),
                    ("census", factual, census, None),
                    ("ordinance", law, ordinance, None),
                    ("nearby-study", adjacent, trial, None),
                )
            ),
            SourceClaimReadSelection(
                tenant_id=recipient.tenant_id,
                cell_id="other-cell",
                subject=recipient.subject,
                claim_id="foreign-cell-claim",
                candidate_ref=factual[0],
                review_ref=factual[1],
                target=census,
            ),
            SourceClaimReadSelection(
                tenant_id="other-tenant",
                cell_id=recipient.cell_id,
                subject=recipient.subject,
                claim_id="foreign-tenant-claim",
                candidate_ref=factual[0],
                review_ref=factual[1],
                target=census,
            ),
        ),
    )
    runtime_root = tmp_path / "runtime-cas"
    client = TestClient(
        create_runtime_api_app(
            cas_root=runtime_root,
            core_runs_root=runtime_root / "runs",
            enable_security_middlewares=True,
            identity_provider=provider,
            cell_registry=cells,
            opa_client=_AllowOPA(),
            authz_enforce=True,
            source_claims=profile,
        )
    )
    prefix = "/api/v1/evidence/source-claims"
    grant, grant_id, key = grants["independent-trial"]
    withdrawal = SourceUseRevocation(
        grant_id=grant.grant_id,
        grant_event_sha256=grant_id,
        holder=grant.holder,
        rights_revision=2,
        reason="publisher-withdrawal",
        issued_at=datetime.now(UTC),
    )
    with client:
        listed = client.get(prefix, headers=headers)
        assert listed.status_code == 200, listed.text
        assert listed.json() == {
            "claim_ids": ["census", "independent-trial", "nearby-study", "ordinance", "trial"]
        }
        assert listed.headers["cache-control"] == "no-store"
        unselected_list = client.get(
            prefix,
            headers={**headers, "Authorization": f"Bearer {second_bearer}"},
        )
        assert unselected_list.status_code == 200
        assert unselected_list.json() == {"claim_ids": []}
        assert unselected_list.headers["cache-control"] == "no-store"
        assert client.get(prefix).status_code in {401, 403}
        before = client.get(f"{prefix}/trial", headers=headers)
        assert before.status_code == 200, before.text
        before_body = before.json()
        assert before_body["scoped_result"] == effect.model_dump(mode="json")
        opposing_before = client.get(f"{prefix}/independent-trial", headers=headers)
        assert opposing_before.status_code == 200, opposing_before.text
        opposing_before_body = opposing_before.json()
        assert opposing_before_body["claim"]["support_status"] == "supported"
        assert opposing_before_body["scoped_result"] == opposing_effect.model_dump(mode="json")
        assert opposing_before_body["historical_ledger_ref"] == opposing_historical_ref.model_dump(
            mode="json"
        )
        assert before_body["scoped_result"] == effect.model_dump(mode="json")
        assert before.headers["cache-control"] == "no-store"

        source_candidate_ref, source_review_ref = causal
        source_candidate = SourceClaimCandidate.model_validate(
            load_core_json_artifact(reopened, source_candidate_ref)
        )
        source_representation = DocumentRepresentation.model_validate_json(
            reopened.get_bytes(source_candidate.representation_ref)
        )
        raw_source_ref = source_representation.raw_ref
        raw_source_path, _ = reopened._paths(raw_source_ref.artifact_id)
        assert raw_source_path.resolve().is_relative_to(cas_root.resolve())
        original_raw_source_bytes = raw_source_path.read_bytes()
        assert original_raw_source_bytes == reopened.get_bytes(raw_source_ref)
        issued_candidate_bytes = reopened.get_bytes(source_candidate_ref)
        issued_review_bytes = reopened.get_bytes(source_review_ref)
        assert source_candidate.source_request.purpose == "bounded-research"

        observed_damage = {}
        for source_damage_mode in ("corrupt_raw_source", "remove_raw_source"):
            assert not raw_source_path.is_symlink() and raw_source_path.stat().st_nlink == 1
            if source_damage_mode == "corrupt_raw_source":
                raw_source_path.write_bytes(original_raw_source_bytes + b"\ncorrupted")
            else:
                raw_source_path.unlink()

            unavailable_claim = read((source_candidate_ref, source_review_ref))
            assert unavailable_claim.support_status is ClaimSupportStatus.NOT_EVALUABLE
            assert "source_claim_current_source_unavailable" in unavailable_claim.blocked_reasons
            assert effect_text not in unavailable_claim.text
            unavailable_scoped_result = result((source_candidate_ref, source_review_ref), trial)
            assert unavailable_scoped_result is None
            unavailable_response = client.get(f"{prefix}/trial", headers=headers)
            assert unavailable_response.status_code == 200, unavailable_response.text
            unavailable_body = unavailable_response.json()
            assert unavailable_body["claim"]["support_status"] == "not_evaluable"
            assert unavailable_body["scoped_result"] is None
            assert unavailable_body["historical_ledger_ref"] == before_body["historical_ledger_ref"]
            assert effect_text not in unavailable_response.text
            assert reopened.get_bytes(source_candidate_ref) == issued_candidate_bytes
            assert reopened.get_bytes(source_review_ref) == issued_review_bytes
            assert source_candidate.source_request.purpose == "bounded-research"

            unaffected_sibling_claim = read(factual)
            assert unaffected_sibling_claim == factual_record
            unaffected_sibling_response = client.get(f"{prefix}/census", headers=headers)
            assert unaffected_sibling_response.status_code == 200, unaffected_sibling_response.text
            assert unaffected_sibling_response.json()["scoped_result"]["denominator"] == 200

            observed_damage[source_damage_mode] = {
                "claim": unavailable_body["claim"]["support_status"],
                "result": unavailable_body["scoped_result"],
                "reason": unavailable_claim.blocked_reasons,
                "independent": unaffected_sibling_response.json()["scoped_result"]["denominator"],
            }
            raw_source_path.write_bytes(original_raw_source_bytes)
            restored_claim = read((source_candidate_ref, source_review_ref))
            assert restored_claim.support_status is ClaimSupportStatus.SUPPORTED
            assert restored_claim.text == effect_text
            restored_scoped_result = result((source_candidate_ref, source_review_ref), trial)
            assert restored_scoped_result == effect
            restored_response = client.get(f"{prefix}/trial", headers=headers)
            assert restored_response.status_code == 200, restored_response.text
            restored_body = restored_response.json()
            assert restored_body["claim"]["support_status"] == "supported"
            assert restored_body["scoped_result"]["value"] == "6"
            assert restored_body["historical_ledger_ref"] == before_body["historical_ledger_ref"]
            assert reopened.get_bytes(raw_source_ref) == original_raw_source_bytes

        legal_http = client.get(f"{prefix}/ordinance", headers=headers)
        assert legal_http.status_code == 200, legal_http.text
        assert legal_http.json()["scoped_result"]["excluded_group"] == _LAW.excluded_group
        mismatched_http = client.get(f"{prefix}/nearby-study", headers=headers)
        assert mismatched_http.status_code == 200, mismatched_http.text
        mismatched_body = mismatched_http.json()
        assert mismatched_body["claim"]["support_status"] == "refuted"
        assert mismatched_body["scoped_result"] is None
        other_reader = client.get(
            f"{prefix}/trial",
            headers={**headers, "Authorization": f"Bearer {second_bearer}"},
        )
        assert other_reader.status_code == 404

        hidden_candidate = client.get(
            f"/api/v1/artifacts/{causal[0].artifact_id}/content", headers=headers
        )
        assert hidden_candidate.status_code != 200
        original_recipient_check = source_claim_routes.hold_source_recipient

        def revoke_before_response(*args):
            rights.revoke(
                SignedSourceUseRevocation(
                    revocation=withdrawal, signature=key.sign(withdrawal.signature_payload()).hex()
                )
            )
            return original_recipient_check(*args)

        with monkeypatch.context() as race:
            race.setattr(source_claim_routes, "hold_source_recipient", revoke_before_response)
            withheld = client.get(f"{prefix}/independent-trial", headers=headers)
            assert withheld.status_code == 403, withheld.text
            assert opposing_text not in withheld.text
        after = client.get(f"{prefix}/independent-trial", headers=headers)
        assert after.status_code == 200, after.text
        after_body = after.json()
        assert after_body["claim"]["support_status"] == "not_evaluable"
        assert after_body["scoped_result"] is None
        assert after_body["historical_ledger_ref"] == opposing_before_body["historical_ledger_ref"]
        assert opposing_text not in after.text
        still_current = client.get(f"{prefix}/trial", headers=headers)
        assert still_current.status_code == 200, still_current.text
        assert still_current.json()["claim"]["support_status"] == "supported"
        assert still_current.json()["scoped_result"] == effect.model_dump(mode="json")
        assert reopened.get_bytes(historical_ref) == historical_bytes
        assert reopened.get_bytes(opposing_historical_ref) == opposing_historical_bytes
        independent_http = client.get(f"{prefix}/census", headers=headers)
        assert independent_http.status_code == 200, independent_http.text
        assert independent_http.json()["scoped_result"]["denominator"] == 200
    recomputed_ref = conflict_projection(causal, opposing, prior_ledger_ref=contested_ref)
    recomputed_ledger = _load_claim_ledger(reopened, recomputed_ref)
    recomputed_claim = recomputed_ledger.claims[0]
    recomputed_assessment = recomputed_claim.metadata["source_conflict_assessment"]
    assert recomputed_claim.support_status is ClaimSupportStatus.SUPPORTED
    assert recomputed_claim.publishability is ClaimPublishability.INTERNAL_ONLY
    assert not recomputed_claim.counterevidence_refs
    assert recomputed_assessment["comparison"] == "opposing_source_unavailable"
    assert recomputed_assessment["current_decision"] == "primary_supported_opposing_unavailable"
    assert recomputed_assessment["record_ref"] is None
    assert recomputed_assessment["index_ref"] is None
    historical_refs = {
        json.dumps(ref, sort_keys=True, separators=(",", ":"))
        for ref in recomputed_assessment["historical_conflict_refs"]
    }
    assert (
        json.dumps(
            conflict_record_ref.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        )
        in historical_refs
    )
    assert (
        json.dumps(
            conflict_index_ref.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        )
        in historical_refs
    )
    assert opposing[0] not in recomputed_ledger.source_artifact_refs
    assert opposing[1] not in recomputed_ledger.source_artifact_refs
    assert reopened.get_bytes(contested_ref) == contested_bytes
    assert reopened.get_bytes(conflict_record_ref) == conflict_record_bytes
    assert reopened.get_bytes(conflict_index_ref) == conflict_index_bytes
    assert result(causal, trial) == effect
    assert read(causal).support_status is ClaimSupportStatus.SUPPORTED
    assert result(opposing, trial) is None
    assert read(opposing).support_status is ClaimSupportStatus.NOT_EVALUABLE
    assert read(factual) == factual_record
    assert reopened.get_bytes(historical_ref) == historical_bytes
    assert reopened.get_bytes(opposing_historical_ref) == opposing_historical_bytes
