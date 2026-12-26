from __future__ import annotations

from polisyos.runtime.quality.case_lifecycle import build_lifecycle_reissue_report


def test_reissue_report_preserves_event_detection_and_replay_time_roles() -> None:
    """A scoped blocking event revises one claim without rewriting its case peer."""

    report = build_lifecycle_reissue_report(
        report_id="lifecycle-time-roles-2026-10",
        case_id="case-time-role-probe",
        claim_ids=("claim/benefit-access", "claim/fiscal-cost"),
        policy_context_events=(
            {
                "event_id": "eligibility-rule-change",
                "event_type": "policy_context_drift",
                "affected_claim_ids": ["claim/benefit-access"],
                "severity": "block",
                "reason": "A changed eligibility rule affects the benefit-access claim.",
                "evidence_ref": "sha256:" + "a" * 64,
                "runtime_event_ref": "event://policy-context/eligibility-rule-change",
                "occurred_at": "2026-04-01T00:00:00+00:00",
                "detected_at": "2026-10-02T09:30:00+00:00",
                "valid_time": "2026-04-01T00:00:00+00:00",
            },
        ),
        generated_at="2026-10-10T00:00:00+00:00",
    )

    impact = report["event_impacts"][0]
    assert impact["time_roles"] == {
        "event_time": "2026-04-01T00:00:00+00:00",
        "detection_time": "2026-10-02T09:30:00+00:00",
        "valid_time": "2026-04-01T00:00:00+00:00",
        "publication_time": None,
        "closure_time": None,
        "replay_time": "2026-10-10T00:00:00+00:00",
    }
    states = {row["claim_id"]: row for row in report["claim_revision_states"]}
    assert states["claim/benefit-access"]["current_validity"] == "revalidation_required"
    assert states["claim/fiscal-cost"]["current_validity"] == "current"
    assert report["public_revision_state"]["closed_case_historical_meaning"] == "preserved"


def test_norm_pack_reissue_reads_complete_lineage_and_changes_only_bound_claims(tmp_path) -> None:
    """Reopen two CAS events, retaining a checked negative and an independent peer."""
    from dataclasses import asdict

    from polisyos.core.artifacts import (
        ArtifactID,
        ArtifactRef,
        FileSystemCAS,
        InputRef,
        PutOptions,
        SchemaInfo,
    )
    from polisyos.fabric.claims.persist import load_json_artifact
    from polisyos.ir.loading.citations import CitationRef, DocumentRef
    from polisyos.ir.loading.norm_pack import NormPack, NormRef, NormRule, RuleType
    from polisyos.lex.normpack.assemble_pack import (
        emit_norm_pack_assemble_event,
        persist_norm_pack_ref,
    )
    from polisyos.lex.normpack.types import (
        NormPackBuildRequest,
        NormPackCoverageSlice,
        NormPackLegalCorpusReview,
        NormPackReviewedProvision,
        NormPackReviewedRelationVersion,
        NormPackSelectionCoverage,
        SelectedDocVersion,
    )

    requirements = ("req-access-exception", "req-fiscal-limit")
    profile_digest = "sha256:" + "a" * 64
    source_versions = {
        "req-access-exception": "doc-access-v1",
        "req-fiscal-limit": "doc-fiscal-v1",
    }

    def ref(letter: str) -> str:
        return "sha256:" + letter * 64

    def event(
        side: str,
        *,
        exception_applies: bool,
        access_version_changed: bool | None = None,
        relation_revision: str | None = None,
        change_fiscal_content: bool = False,
        source_census_status: str = "complete",
        review_input_profile: str | None = None,
        extra_legal_review_input: bool = False,
        as_of: str = "2026-12-01",
        review_ref_letter: str | None = None,
        event_domain: str = "benefits",
    ):
        versions = dict(source_versions)
        fragments = {
            "req-access-exception": "fragment-access-v1",
            "req-fiscal-limit": "fragment-fiscal-v1",
        }
        if access_version_changed is None:
            access_version_changed = side == "current"
        if access_version_changed:
            versions["req-access-exception"] = "doc-access-v2"
            fragments["req-access-exception"] = "fragment-access-v2"
        if relation_revision is None:
            relation_revision = side
        reviewed = tuple(
            NormPackReviewedProvision(
                requirement_id=requirement,
                doc_source_id=f"source-{requirement}",
                doc_version_id=versions[requirement],
                target_provision_id=f"provision-{requirement}",
                relation_ref_identity=(
                    ref(
                        "b"
                        if requirement == "req-access-exception" and relation_revision == "original"
                        else (
                            "c"
                            if requirement == "req-access-exception"
                            and relation_revision == "current"
                            else "8"
                        )
                    ),
                    "legal.relation",
                    "application/json",
                    profile_digest,
                ),
                span_offset_start=0,
                span_offset_end=32,
                candidate_fragment_ids=(fragments[requirement],),
                selected_fragment_ids=(fragments[requirement],),
                status="verified",
            )
            for requirement in requirements
        )
        review_ref = ArtifactRef(
            artifact_id=ref(review_ref_letter or ("d" if side == "original" else "e")),
            kind="lex.legal_corpus_review",
            media_type="application/json",
            manifest_profile_sha256=profile_digest,
        )
        review_input_ref = (
            review_ref.model_copy(update={"manifest_profile_sha256": review_input_profile})
            if review_input_profile is not None
            else review_ref
        )
        review = NormPackLegalCorpusReview(
            review_ref_identity=(
                str(review_ref.artifact_id),
                review_ref.kind,
                review_ref.media_type,
                profile_digest,
            ),
            profile_ref_identity=(
                ref("f"),
                "lex.legal_corpus_profile",
                "application/json",
                profile_digest,
            ),
            jurisdiction="ua",
            domain="benefits",
            territory="ua",
            population="eligible-residents",
            purpose="eligibility-review",
            audience="candidate",
            review_start="2026-01-01",
            review_end="2026-12-31",
            knowledge_cutoff="2026-12-31",
            segment_start="2026-01-01",
            segment_end="2027-01-01",
            action_ids=("review_eligibility",),
            action_coverage=(("review_eligibility", "verified_source_basis"),),
            expected_requirement_ids=requirements,
            verified_requirement_ids=requirements,
            selected_requirement_ids=requirements,
            verified_relation_versions=tuple(
                NormPackReviewedRelationVersion(
                    requirement_id=requirement,
                    doc_source_id=f"source-{requirement}",
                    doc_version_id=versions[requirement],
                    relation_ref_identity=reviewed[index].relation_ref_identity,
                )
                for index, requirement in enumerate(requirements)
            ),
            reviewed_provisions=reviewed,
            unverified_requirements=(),
            unexpected_relation_identities=(),
            refused_relation_reasons=(),
        )
        complete = NormPackCoverageSlice(
            candidate_ids=requirements,
            candidate_count=len(requirements),
            selected_ids=requirements,
            omitted_ids=(),
            status="complete",
        )
        coverage = NormPackSelectionCoverage(
            documents=complete,
            provisions=complete,
            claims=complete,
            selection_policy_id="normpack_select_v1",
            source_snapshot_refs=(str(review_ref.artifact_id),),
            rule_ids=("rule-access-exception", "rule-fiscal-limit")
            if exception_applies
            else ("rule-fiscal-limit",),
            source_census_status=source_census_status,
            source_census_basis="legal_corpus_review",
            legal_corpus_review=review,
        )
        rules = [
            NormRule(
                norm_id="rule-fiscal-limit",
                provision_refs=[
                    NormRef(
                        provision_id=fragments["req-fiscal-limit"],
                        citations=[
                            CitationRef(
                                doc=DocumentRef(
                                    doc_id="doc-req-fiscal-limit",
                                    doc_version_id=versions["req-fiscal-limit"],
                                ),
                                fragment_id=fragments["req-fiscal-limit"],
                                text_hash=ref("1"),
                            )
                        ],
                    )
                ],
                rule_type=RuleType.OBLIGATION,
                description=(
                    "Retain the independently reviewed fiscal limit."
                    + (" Updated." if change_fiscal_content else "")
                ),
            )
        ]
        if exception_applies:
            rules.append(
                NormRule(
                    norm_id="rule-access-exception",
                    provision_refs=[
                        NormRef(
                            provision_id=fragments["req-access-exception"],
                            citations=[
                                CitationRef(
                                    doc=DocumentRef(
                                        doc_id="doc-req-access-exception",
                                        doc_version_id=versions["req-access-exception"],
                                    ),
                                    fragment_id=fragments["req-access-exception"],
                                    text_hash=ref("2"),
                                )
                            ],
                        )
                    ],
                    rule_type=RuleType.PERMISSION,
                    description="Candidate exception provision; not an authority decision.",
                )
            )
        selected = [
            SelectedDocVersion(
                doc_source_id=f"source-{requirement}",
                doc_version_id=versions[requirement],
                doc_meta_artifact_id=ref("3" if side == "original" else "4"),
                selection_policy_id="version_index_v1",
                used_version_index_artifact_id=ref("5"),
                effective_from="2026-01-01",
                effective_to=None,
                effective_to_status="open",
            )
            for requirement in requirements
        ]
        cas = event.cas
        norm_pack = NormPack(
            pack_id=f"normpack.{side}",
            jurisdiction="ua",
            effective_date=as_of,
            norms=rules,
            metadata={
                "domain": "benefits",
                "selection_coverage": asdict(coverage),
            },
        )
        norm_pack_ref = persist_norm_pack_ref(
            cas=cas,
            norm_pack=norm_pack,
            provision_index_artifact_ids=[],
            claim_set_artifact_ids=[],
            conflict_resolution_artifact_ids=[],
            trust_assessment_artifact_ids=[],
            selected_doc_meta_artifact_ids=tuple(
                sorted({row.doc_meta_artifact_id for row in selected})
            ),
            legal_corpus_review_ref=review_input_ref,
        )
        if extra_legal_review_input:
            selected_manifest = cas.get_manifest_by_profile(
                norm_pack_ref.artifact_id,
                norm_pack_ref.manifest_profile_sha256,
            )
            norm_pack_ref = cas.put_json(
                norm_pack.model_dump(mode="python"),
                opts=PutOptions(
                    kind="lex.norm_pack",
                    media_type="application/json",
                    schema=SchemaInfo(name="polisyos.ir.NormPack", version="1.0"),
                    inputs=[
                        *selected_manifest.inputs,
                        InputRef(
                            artifact_id=ArtifactID.model_validate(ref("7")),
                            role="legal_corpus_review",
                            manifest_profile_sha256=profile_digest,
                        ),
                    ],
                ),
                return_selected_profile=True,
            )
        norm_pack_artifact_id = str(norm_pack_ref.artifact_id)
        result = emit_norm_pack_assemble_event(
            cas=cas,
            fact_log_root=tmp_path / "facts",
            request=NormPackBuildRequest(jurisdiction="ua", as_of=as_of, domain="benefits"),
            jurisdiction_norm="ua",
            as_of_norm=as_of,
            domain_norm=event_domain,
            selected_doc_versions=selected,
            selected_fragment_ids=sorted(fragments.values()),
            norm_claim_ids=[],
            conflict_set_ids=[],
            trust_assessment_ids=[],
            claim_set_artifact_ids=[],
            provision_index_artifact_ids=[],
            conflict_resolution_artifact_ids=[],
            norm_pack_world_id=f"normpack-{side}",
            norm_pack_artifact_id=norm_pack_artifact_id,
            norm_pack_manifest_profile_sha256=norm_pack_ref.manifest_profile_sha256,
            norm_rules=rules,
            semantic_facts=[],
            segment_name=(
                f"normpack-{side}" + ("-fiscal-content-change" if change_fiscal_content else "")
            ),
            counts={"docs": 2, "provisions": 2, "claims": 0, "rules": len(rules)},
            selection_coverage=coverage,
            legal_corpus_review_ref=review_input_ref,
        )
        return str(result[0]), str(result[1]), load_json_artifact(cas, result[1])

    event.cas = FileSystemCAS(tmp_path / "cas")
    _original_event_id, original_ref, original_payload = event("original", exception_applies=False)
    _current_event_id, current_ref, current_payload = event("current", exception_applies=True)
    context = {
        "original_event_ref": original_ref,
        "original_norm_pack_ref": original_payload["props"]["norm_pack_artifact_ref"],
        "current_event_ref": current_ref,
        "current_norm_pack_ref": current_payload["props"]["norm_pack_artifact_ref"],
        "occurred_at": "2026-07-01T00:00:00+00:00",
        "detected_at": "2026-07-02T00:00:00+00:00",
    }
    bindings = {
        "claim/access": ("req-access-exception",),
        "claim/fiscal": ("req-fiscal-limit",),
    }
    targeted = build_lifecycle_reissue_report(
        report_id="normpack-reissue-pair",
        case_id="case-normpack-pair",
        claim_ids=tuple(bindings),
        claim_requirement_bindings=bindings,
        norm_pack_replay_context=context,
        norm_pack_cas=event.cas,
        generated_at="2026-07-03T00:00:00+00:00",
    )
    impact = next(row for row in targeted["event_impacts"] if row["event_family"] == "norm_pack")
    assert targeted["capability_reality"]["capability_state"] == "implemented_but_not_orchestrated"
    states = {row["claim_id"]: row for row in targeted["claim_revision_states"]}
    assert impact["affected_claim_ids"] == ["claim/access"]
    assert impact["affected_requirement_ids"] == ["req-access-exception"]
    assert impact["norm_pack_lineage"]["original_event_ref"] == original_ref
    assert impact["norm_pack_lineage"]["current_event_ref"] == current_ref
    assert impact["norm_pack_lineage"]["negative_basis_status"] == "scoped_complete_review"
    original_rule_refs = {
        row["norm_id"]: row["rule_content_ref"]
        for row in original_payload["props"]["norm_rule_lineage"]
    }
    current_rule_refs = {
        row["norm_id"]: row["rule_content_ref"]
        for row in current_payload["props"]["norm_rule_lineage"]
    }
    assert original_rule_refs["rule-fiscal-limit"] == current_rule_refs["rule-fiscal-limit"]
    assert current_rule_refs["rule-fiscal-limit"].startswith("normrule.sha256_")
    old_exception = next(
        row
        for row in impact["norm_pack_lineage"]["changed_requirements"]
        if row["requirement_id"] == "req-access-exception"
    )
    assert old_exception["original"]["disposition"] == "reviewed_no_norm_rule_emitted"
    assert old_exception["current"]["disposition"] == "applied"
    assert (
        old_exception["current"]["applied_norm_lineage"][0]["rule_content_ref"]
        == (current_rule_refs["rule-access-exception"])
    )
    assert states["claim/access"]["current_validity"] == "revalidation_required"
    assert states["claim/fiscal"]["current_validity"] == "current"
    assert states["claim/fiscal"]["affected_event_ids"] == []

    original_rows = {
        row["requirement_id"]: row
        for row in original_payload["props"]["norm_pack_requirement_lineage"]
    }
    current_rows = {
        row["requirement_id"]: row
        for row in current_payload["props"]["norm_pack_requirement_lineage"]
    }
    full_replay_affected_claims = [
        claim_id
        for claim_id, requirement_ids in bindings.items()
        if any(
            original_rows[requirement_id] != current_rows[requirement_id]
            for requirement_id in requirement_ids
        )
    ]
    assert full_replay_affected_claims == ["claim/access"]
    full_rebuild = build_lifecycle_reissue_report(
        report_id="normpack-reissue-pair",
        case_id="case-normpack-pair",
        claim_ids=tuple(bindings),
        policy_context_events=(
            {
                "event_id": "independent-full-normpack-replay",
                "event_type": "norm_pack_requirement_change",
                "affected_claim_ids": full_replay_affected_claims,
                "lifecycle_action": "partial_reissue",
                "reason": "Full enumeration of every case claim against each reviewed requirement.",
                "evidence_ref": current_payload["props"]["norm_pack_artifact_ref"],
                "runtime_event_ref": "event://lex/normpack-full-replay",
                "valid_time": current_payload["props"]["as_of"],
                "occurred_at": context["occurred_at"],
                "detected_at": context["detected_at"],
            },
        ),
        generated_at="2026-07-03T00:00:00+00:00",
    )
    full_states = {row["claim_id"]: row for row in full_rebuild["claim_revision_states"]}
    for claim_id, state in states.items():
        rebuilt_state = full_states[claim_id]
        assert rebuilt_state["current_validity"] == state["current_validity"]
        assert rebuilt_state["lifecycle_action"] == state["lifecycle_action"]
        assert rebuilt_state["public_revision_status"] == state["public_revision_status"]
        assert rebuilt_state["public_diff_required"] == state["public_diff_required"]
    assert (
        full_rebuild["public_revision_state"]["current_case_validity"]
        == targeted["public_revision_state"]["current_case_validity"]
    )
    assert (
        full_rebuild["public_revision_state"]["public_diff_required"]
        == targeted["public_revision_state"]["public_diff_required"]
    )

    repeated = build_lifecycle_reissue_report(
        report_id="normpack-reissue-pair",
        case_id="case-normpack-pair",
        claim_ids=tuple(bindings),
        claim_requirement_bindings=bindings,
        norm_pack_replay_context=context,
        norm_pack_cas=event.cas,
        generated_at="2026-07-03T00:00:00+00:00",
    )
    assert repeated["event_impacts"][0]["event_id"] == impact["event_id"]

    independent = build_lifecycle_reissue_report(
        report_id="normpack-independent-case",
        case_id="case-normpack-independent",
        claim_ids=("claim/fiscal",),
        claim_requirement_bindings={"claim/fiscal": ("req-fiscal-limit",)},
        norm_pack_replay_context=context,
        norm_pack_cas=event.cas,
        generated_at="2026-07-03T00:00:00+00:00",
    )
    assert independent["event_impacts"] == []
    assert independent["claim_revision_states"][0]["current_validity"] == "current"

    original_rule_event_id, content_original_ref, content_original_payload = event(
        "original",
        exception_applies=True,
        access_version_changed=False,
        relation_revision="original",
    )
    current_rule_event_id, content_current_ref, content_current_payload = event(
        "current",
        exception_applies=True,
        access_version_changed=False,
        relation_revision="original",
        change_fiscal_content=True,
    )
    assert original_rule_event_id != current_rule_event_id
    content_change = build_lifecycle_reissue_report(
        report_id="normpack-rule-content-reissue",
        case_id="case-normpack-pair",
        claim_ids=tuple(bindings),
        claim_requirement_bindings=bindings,
        norm_pack_replay_context={
            "original_event_ref": content_original_ref,
            "original_norm_pack_ref": content_original_payload["props"]["norm_pack_artifact_ref"],
            "current_event_ref": content_current_ref,
            "current_norm_pack_ref": content_current_payload["props"]["norm_pack_artifact_ref"],
        },
        norm_pack_cas=event.cas,
        generated_at="2026-07-03T00:00:00+00:00",
    )
    content_impact = next(
        row for row in content_change["event_impacts"] if row["event_family"] == "norm_pack"
    )
    assert content_impact["affected_claim_ids"] == ["claim/fiscal"]
    assert content_impact["affected_requirement_ids"] == ["req-fiscal-limit"]
    original_content_rule = next(
        row
        for row in content_original_payload["props"]["norm_rule_lineage"]
        if row["norm_id"] == "rule-fiscal-limit"
    )
    current_content_rule = next(
        row
        for row in content_current_payload["props"]["norm_rule_lineage"]
        if row["norm_id"] == "rule-fiscal-limit"
    )
    assert original_content_rule["rule_content_ref"] != current_content_rule["rule_content_ref"]

    _date_original_event_id, date_original_ref, date_original_payload = event(
        "original",
        exception_applies=False,
        access_version_changed=False,
        relation_revision="original",
        review_ref_letter="d",
        as_of="2026-12-01",
    )
    _date_current_event_id, date_current_ref, date_current_payload = event(
        "current",
        exception_applies=False,
        access_version_changed=False,
        relation_revision="original",
        review_ref_letter="d",
        as_of="2026-11-01",
    )
    date_context = {
        "original_event_ref": date_original_ref,
        "original_norm_pack_ref": date_original_payload["props"]["norm_pack_artifact_ref"],
        "current_event_ref": date_current_ref,
        "current_norm_pack_ref": date_current_payload["props"]["norm_pack_artifact_ref"],
    }
    date_change = build_lifecycle_reissue_report(
        report_id="normpack-applicability-date-reissue",
        case_id="case-normpack-pair",
        claim_ids=tuple(bindings),
        claim_requirement_bindings=bindings,
        norm_pack_replay_context=date_context,
        norm_pack_cas=event.cas,
        generated_at="2026-07-03T00:00:00+00:00",
    )
    date_impact = next(
        row for row in date_change["event_impacts"] if row["event_family"] == "norm_pack"
    )
    assert date_impact["affected_claim_ids"] == ["claim/access", "claim/fiscal"]
    assert date_impact["affected_requirement_ids"] == list(requirements)
    date_lineage = date_impact["norm_pack_lineage"]
    assert date_lineage["original_applicability_scope"]["as_of"] == "2026-12-01"
    assert date_lineage["current_applicability_scope"]["as_of"] == "2026-11-01"
    assert all(
        row["change_reasons"] == ["applicability_date_changed"]
        for row in date_lineage["changed_requirements"]
    )
    date_states = {row["claim_id"]: row for row in date_change["claim_revision_states"]}
    assert all(
        state["current_validity"] == "revalidation_required" for state in date_states.values()
    )
    repeated_date_change = build_lifecycle_reissue_report(
        report_id="normpack-applicability-date-reissue",
        case_id="case-normpack-pair",
        claim_ids=tuple(bindings),
        claim_requirement_bindings=bindings,
        norm_pack_replay_context=date_context,
        norm_pack_cas=event.cas,
        generated_at="2026-07-03T00:00:00+00:00",
    )
    repeated_date_impact = next(
        row for row in repeated_date_change["event_impacts"] if row["event_family"] == "norm_pack"
    )
    assert repeated_date_impact["event_id"] == date_impact["event_id"]

    _limited_event_id, limited_event_ref, limited_event_payload = event(
        "current",
        exception_applies=True,
        source_census_status="limited",
    )
    incomplete = {
        "original_event_ref": original_ref,
        "original_norm_pack_ref": original_payload["props"]["norm_pack_artifact_ref"],
        "current_event_ref": limited_event_ref,
        "current_norm_pack_ref": limited_event_payload["props"]["norm_pack_artifact_ref"],
    }
    blocked = build_lifecycle_reissue_report(
        report_id="normpack-incomplete-profile",
        case_id="case-normpack-pair",
        claim_ids=tuple(bindings),
        claim_requirement_bindings=bindings,
        norm_pack_replay_context=incomplete,
        norm_pack_cas=event.cas,
        generated_at="2026-07-03T00:00:00+00:00",
    )
    assert blocked["status"] == "fail"
    assert "policy_design_norm_pack_replay_scope_not_established" in {
        row["code"] for row in blocked["issues"]
    }

    _mismatched_profile_event_id, mismatched_profile_ref, mismatched_profile_payload = event(
        "current",
        exception_applies=True,
        review_input_profile=ref("9"),
    )
    mismatched_profile = build_lifecycle_reissue_report(
        report_id="normpack-review-profile-mismatch",
        case_id="case-normpack-pair",
        claim_ids=tuple(bindings),
        claim_requirement_bindings=bindings,
        norm_pack_replay_context={
            "original_event_ref": original_ref,
            "original_norm_pack_ref": original_payload["props"]["norm_pack_artifact_ref"],
            "current_event_ref": mismatched_profile_ref,
            "current_norm_pack_ref": mismatched_profile_payload["props"]["norm_pack_artifact_ref"],
        },
        norm_pack_cas=event.cas,
        generated_at="2026-07-03T00:00:00+00:00",
    )
    assert mismatched_profile["status"] == "fail"
    assert "policy_design_norm_pack_replay_scope_not_established" in {
        row["code"] for row in mismatched_profile["issues"]
    }
    assert not any(
        row["event_family"] == "norm_pack" for row in mismatched_profile["event_impacts"]
    )

    _mismatched_scope_event_id, mismatched_scope_ref, mismatched_scope_payload = event(
        "current",
        exception_applies=True,
        event_domain="housing",
    )
    mismatched_scope = build_lifecycle_reissue_report(
        report_id="normpack-applicability-scope-mismatch",
        case_id="case-normpack-pair",
        claim_ids=tuple(bindings),
        claim_requirement_bindings=bindings,
        norm_pack_replay_context={
            "original_event_ref": original_ref,
            "original_norm_pack_ref": original_payload["props"]["norm_pack_artifact_ref"],
            "current_event_ref": mismatched_scope_ref,
            "current_norm_pack_ref": mismatched_scope_payload["props"]["norm_pack_artifact_ref"],
        },
        norm_pack_cas=event.cas,
        generated_at="2026-07-03T00:00:00+00:00",
    )
    assert mismatched_scope["status"] == "fail"
    assert not any(row["event_family"] == "norm_pack" for row in mismatched_scope["event_impacts"])

    _extra_review_event_id, extra_review_ref, extra_review_payload = event(
        "current",
        exception_applies=True,
        extra_legal_review_input=True,
    )
    extra_review = build_lifecycle_reissue_report(
        report_id="normpack-extra-review-input",
        case_id="case-normpack-pair",
        claim_ids=tuple(bindings),
        claim_requirement_bindings=bindings,
        norm_pack_replay_context={
            "original_event_ref": original_ref,
            "original_norm_pack_ref": original_payload["props"]["norm_pack_artifact_ref"],
            "current_event_ref": extra_review_ref,
            "current_norm_pack_ref": extra_review_payload["props"]["norm_pack_artifact_ref"],
        },
        norm_pack_cas=event.cas,
        generated_at="2026-07-03T00:00:00+00:00",
    )
    assert extra_review["status"] == "fail"
    assert "policy_design_norm_pack_replay_scope_not_established" in {
        row["code"] for row in extra_review["issues"]
    }
    assert not any(row["event_family"] == "norm_pack" for row in extra_review["event_impacts"])

    missing = dict(context)
    missing["current_event_ref"] = "sha256:" + "0" * 64
    removed = build_lifecycle_reissue_report(
        report_id="normpack-removed-event-ref",
        case_id="case-normpack-pair",
        claim_ids=tuple(bindings),
        claim_requirement_bindings=bindings,
        norm_pack_replay_context=missing,
        norm_pack_cas=event.cas,
        generated_at="2026-07-03T00:00:00+00:00",
    )
    assert removed["status"] == "fail"
    assert not any(row["event_family"] == "norm_pack" for row in removed["event_impacts"])

    swapped = dict(context)
    swapped["current_event_ref"] = original_ref
    rejected_swap = build_lifecycle_reissue_report(
        report_id="normpack-swapped-event-ref",
        case_id="case-normpack-pair",
        claim_ids=tuple(bindings),
        claim_requirement_bindings=bindings,
        norm_pack_replay_context=swapped,
        norm_pack_cas=event.cas,
        generated_at="2026-07-03T00:00:00+00:00",
    )
    assert rejected_swap["status"] == "fail"
    assert not any(row["event_family"] == "norm_pack" for row in rejected_swap["event_impacts"])
