# ruff: noqa: S101

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from polisyos.runtime.quality.producer_pipeline import _scholar_pipeline_bindings
from polisyos.scholar_requirement import (
    ScholarClaimRequirementSeed,
    ScholarSupportRequirementCompilationResult,
    ScholarSupportRequirementCompiler,
    ScholarSupportRequirementSpec,
    build_scholar_capability_requirement_bindings,
    normalize_scholar_support_requirement_specs,
    requirement_specs_by_claim,
    scholar_support_requirement_audit_surface,
    write_scholar_support_requirement_result,
)


def test_compiler_emits_serious_claim_support_requirement_spec() -> None:
    compiler = ScholarSupportRequirementCompiler()

    result = compiler.compile(
        {
            "run_id": "run.scholar.w7d",
            "authority_level": "production",
            "claims": [
                {
                    "claim_id": "claim.causal.1",
                    "claim_text": "Credit guarantees improve MSME survival.",
                    "claim_type": "causal",
                    "claim_family": "causal",
                    "claim_use": "decision_support",
                    "obligation_refs": ["obligation.academic_support"],
                    "concept_spine_refs": ["concept.msme_survival"],
                }
            ],
        }
    )

    spec = result.requirements[0]

    assert result.capability_reality_label == "implemented"
    assert spec.requirement_id == "scholar-support:run.scholar.w7d:claim.causal.1"
    assert spec.required_publication_tier == "peer_reviewed"
    assert spec.recency_days == 730
    assert spec.required_replication_count == 2
    assert spec.required_independence_breadth == 2
    assert spec.required_citation_network_depth == 2
    assert spec.participation_like_claim is False
    assert spec.participation_claim_use_allowed == "academic_support"
    assert {rule.collapse_on for rule in spec.dependent_corpus_collapse_rules} >= {
        "underlying_study_id",
        "dataset_id",
        "author_pool",
        "institution_pool",
        "citation_network",
        "replication_lineage",
    }


def test_compiler_downgrades_participation_like_publication_authority() -> None:
    compiler = ScholarSupportRequirementCompiler()

    result = compiler.compile(
        {
            "run_id": "run.scholar.participation",
            "authority_level": "production",
            "claims": [
                {
                    "claim_id": "claim.preference.1",
                    "claim_text": "Affected MSMEs prefer credit guarantees.",
                    "claim_type": "factual",
                    "claim_family": "preference",
                    "claim_use": "prevalence",
                    "population_scope": "affected_population",
                }
            ],
        }
    )

    spec = result.requirements[0]

    assert spec.participation_like_claim is True
    assert spec.required_publication_tier == "grey_literature"
    assert spec.participation_claim_use_requested == "prevalence"
    assert spec.participation_claim_use_allowed == "context-only"
    assert spec.authority_boundary == "academic_publication_not_participation_provenance"
    assert "FT-ADR-02" in spec.decision_refs
    assert "P14" in spec.pattern_guards


def test_public_voice_and_population_opinion_aliases_share_the_participation_firewall() -> None:
    compiler = ScholarSupportRequirementCompiler()
    cases = (
        ("public_statement", "population_support"),
        ("social-media-opinion", "representative_support"),
        ("public_utterance", "prevalence"),
    )

    for index, (family, use) in enumerate(cases):
        result = compiler.compile(
            {
                "run_id": f"run.public-voice.{index}",
                "authority_level": "production",
                "claims": [
                    {
                        "claim_id": f"claim.public-voice.{index}",
                        "claim_text": "Residents support the proposal.",
                        "claim_family": family,
                        "claim_use": use,
                    }
                ],
            }
        )
        spec = result.requirements[0]
        assert spec.participation_like_claim is True
        assert spec.participation_claim_use_allowed == "context-only"
        assert spec.authority_boundary == "academic_publication_not_participation_provenance"


def test_public_opinion_spec_cannot_downgrade_to_generic_academic_support() -> None:
    payload = (
        ScholarSupportRequirementCompiler()
        .compile(
            {
                "run_id": "run.public-voice.invalid",
                "claims": [
                    {
                        "claim_id": "claim.public-voice.invalid",
                        "claim_text": "Residents support the proposal.",
                        "claim_family": "public_statement",
                        "claim_use": "population_support",
                    }
                ],
            }
        )
        .requirements[0]
        .model_dump(mode="json")
    )
    payload["participation_like_claim"] = False
    payload["participation_claim_use_allowed"] = "academic_support"
    payload["authority_boundary"] = "scholar_academic_support_only"

    with pytest.raises(ValidationError, match="participation-like Scholar requirements"):
        ScholarSupportRequirementSpec.model_validate(payload)


def test_spec_is_strict_and_requires_nontrivial_collapse_rules() -> None:
    with pytest.raises(ValidationError):
        ScholarClaimRequirementSeed(
            claim_id="claim.extra",
            claim_text="A claim.",
            unexpected="not allowed",
        )

    with pytest.raises(ValidationError):
        ScholarSupportRequirementSpec(
            requirement_id="scholar-support:bad",
            claim_id="claim.bad",
            claim_text="Bad spec.",
            required_publication_tier="peer_reviewed",
            recency_days=365,
            required_replication_count=2,
            required_independence_breadth=2,
            required_citation_network_depth=1,
            dependent_corpus_collapse_rules=[],
        )


def test_scholar_requirement_result_is_persisted_for_adapter_replay(tmp_path) -> None:
    result = ScholarSupportRequirementCompiler().compile(
        {
            "run_id": "run.scholar.w7d",
            "authority_level": "production",
            "claims": [
                {
                    "claim_id": "claim.causal.1",
                    "claim_text": "Credit guarantees improve MSME survival.",
                    "claim_type": "causal",
                    "claim_family": "causal",
                    "claim_use": "decision_support",
                }
            ],
        }
    )

    path = write_scholar_support_requirement_result(result, tmp_path)
    persisted = json.loads(path.read_text(encoding="utf-8"))
    surface = scholar_support_requirement_audit_surface(result)

    assert path.name == "run.scholar.w7d-scholar-support-requirements.json"
    assert persisted["schema_version"] == "policyos.scholar.support_requirement_result.v1"
    assert persisted["runtime_event_ref"] == "event://scholar-requirement/run.scholar.w7d"
    assert surface["surface"] == "scholar_requirement.audit_surface"
    assert surface["summary"]["requirement_count"] == 1
    assert surface["authority_boundary"]["authoritative_for"] == [
        "scholar_support_requirements",
        "scholar_independence_preconditions",
        "scholar_participation_firewall",
    ]


def test_scholar_consumes_construct_linked_skg_capabilities_and_degrades_low_transport() -> None:
    spec = (
        ScholarSupportRequirementCompiler()
        .compile(
            {
                "run_id": "run.scholar.phase5",
                "authority_level": "production",
                "claims": [
                    {
                        "claim_id": "claim.firm_survival",
                        "claim_text": "Credit access improves firm survival.",
                        "claim_type": "causal",
                        "claim_family": "causal",
                        "claim_use": "decision_support",
                        "concept_spine_refs": ["concept:firm_survival"],
                    }
                ],
            }
        )
        .requirements[0]
    )

    report = build_scholar_capability_requirement_bindings(
        scholar_support_requirement_specs=[spec],
        capability_bindings=[
            {
                "requirement_id": spec.requirement_id,
                "status": "selected_context_only",
                "selected_capability_ref": "capability:scholar_firm_survival_edges",
                "construct_ref": "construct:firm_survival",
                "capability_index_ref": "capability-index:phase5",
                "construct_registry_ref": "construct-registry:v1",
                "authority_composition_rule_ref": "capability-authority-v1.0",
                "modality": ["scholar_claim"],
                "evidence_mode": "scholarly_causal_support",
                "metadata": {
                    "ac_skg_edge_refs": ["ac_skg_edges:credit_access__firm_survival"],
                    "ac_skg_transport_score_refs": ["ac_skg_transport_scores:ua_wartime_msme"],
                    "transport_score": 0.42,
                    "ac_skg_contested_edge_refs": [
                        "ac_skg_contested_edges:credit_access__firm_survival"
                    ],
                    "ac_parameter_estimate_refs": [
                        "ac_parameter_estimates:credit_survival_hazard_ratio"
                    ],
                    "ac_boundary_condition_refs": ["ac_boundary_conditions:registered_firms_only"],
                },
            }
        ],
    )

    link = report["support_links"][0]
    blocker = next(
        row
        for row in report["literature_deficit_blockers"]
        if row["code"] == "scholar_capability_transport_below_floor"
    )

    assert report["status"] == "blocked"
    assert link["capability_ref"] == "capability:scholar_firm_survival_edges"
    assert link["construct_ref"] == "construct:firm_survival"
    assert link["ac_skg_edge_refs"] == ["ac_skg_edges:credit_access__firm_survival"]
    assert link["ac_skg_transport_score_refs"] == ["ac_skg_transport_scores:ua_wartime_msme"]
    assert link["transport_score"] == 0.42
    assert link["authority_degradation_reason"] == "transport_score_below_0_5"
    assert blocker["code"] == "scholar_capability_transport_below_floor"
    assert blocker["capability_ref"] == "capability:scholar_firm_survival_edges"
    assert any(row.disposition == "blocked" for row in _scholar_pipeline_bindings(report))


_MISSING_SCORE = object()


def _test_spec(
    *,
    concept_spine_refs: list[str] | None = None,
    claim_id: str = "claim.firm_survival",
) -> ScholarSupportRequirementSpec:
    return (
        ScholarSupportRequirementCompiler()
        .compile(
            {
                "run_id": "run.scholar.binding",
                "authority_level": "production",
                "claims": [
                    {
                        "claim_id": claim_id,
                        "claim_text": "Credit access improves firm survival.",
                        "claim_type": "causal",
                        "claim_family": "causal",
                        "claim_use": "decision_support",
                        "concept_spine_refs": concept_spine_refs or ["concept:firm_survival"],
                    }
                ],
            }
        )
        .requirements[0]
    )


def _test_binding(
    spec: ScholarSupportRequirementSpec,
    *,
    capability_ref: str = "capability:firm_survival",
    status: str = "selected_exact",
    construct_ref: str = "construct:firm_survival",
    exact: bool = True,
    transport_score: object = 0.8,
) -> dict[str, object]:
    binding: dict[str, object] = {
        "status": status,
        "construct_ref": construct_ref,
        "modality": ["scholar_claim"],
        "evidence_mode": "scholarly_causal_support",
        "metadata": {
            "ac_skg_edge_refs": ["ac_skg_edge:credit_access_firm_survival"],
            "ac_skg_transport_score_refs": ["ac_skg_transport_score:firm_survival"],
        },
    }
    if status.startswith("selected_"):
        binding["selected_capability_ref"] = capability_ref
        binding["authority_envelope_result"] = "admissible"
        binding["satisfies_claim_evidence"] = True
    else:
        binding["capability_ref"] = capability_ref
    if exact:
        binding["requirement_id"] = spec.requirement_id
    if transport_score is not _MISSING_SCORE:
        metadata = binding["metadata"]
        assert isinstance(metadata, dict)
        metadata["transport_score"] = transport_score
    return binding


def test_requirement_normalization_rejects_hidden_invalid_and_duplicate_rows() -> None:
    spec = _test_spec()

    assert normalize_scholar_support_requirement_specs(None) == []
    with pytest.raises(TypeError):
        normalize_scholar_support_requirement_specs(7)
    with pytest.raises(ValueError, match="sequence index 1"):
        normalize_scholar_support_requirement_specs([spec, object()])
    with pytest.raises(ValueError, match="sequence index 1"):
        normalize_scholar_support_requirement_specs([spec, {"requirement_id": "invalid"}])

    result = ScholarSupportRequirementCompilationResult(
        run_id="duplicate-claims",
        requirements=[spec, spec],
    )
    with pytest.raises(ValueError, match="duplicate claim_id"):
        normalize_scholar_support_requirement_specs(result)
    with pytest.raises(ValueError, match="duplicate claim_id"):
        requirement_specs_by_claim([spec, spec])

    other_claim = _test_spec(claim_id="claim.other").model_copy(
        update={"requirement_id": spec.requirement_id}
    )
    duplicate_requirement = ScholarSupportRequirementCompilationResult(
        run_id="duplicate-requirements",
        requirements=[spec, other_claim],
    )
    with pytest.raises(ValueError, match="duplicate requirement_id"):
        normalize_scholar_support_requirement_specs(duplicate_requirement)
    with pytest.raises(ValueError, match="duplicate requirement_id"):
        requirement_specs_by_claim([spec, other_claim])


def test_conflicting_selected_exact_bindings_block_with_stable_competing_refs() -> None:
    spec = _test_spec()
    first = _test_binding(spec, capability_ref="capability:first")
    second = _test_binding(spec, capability_ref="capability:second")

    reports = [
        build_scholar_capability_requirement_bindings(
            scholar_support_requirement_specs=[spec],
            capability_bindings=rows,
        )
        for rows in ([first, second], [second, first])
    ]

    for report in reports:
        blocker = report["literature_deficit_blockers"][0]
        assert report["status"] == "blocked"
        assert report["support_links"] == []
        assert blocker["code"] == "scholar_capability_binding_ambiguous"
        assert blocker["capability_refs"] == ["capability:first", "capability:second"]
        assert blocker["selected_capability_refs"] == blocker["capability_refs"]
    assert reports[0]["literature_deficit_blockers"] == reports[1]["literature_deficit_blockers"]


def test_candidate_exact_binding_cannot_be_promoted_by_selected_construct_fallback() -> None:
    spec = _test_spec()
    exact_candidate = _test_binding(
        spec,
        capability_ref="capability:candidate",
        status="candidate",
    )
    weak_selected = _test_binding(
        spec,
        capability_ref="capability:construct-fallback",
        exact=False,
    )

    report = build_scholar_capability_requirement_bindings(
        scholar_support_requirement_specs=[spec],
        capability_bindings=[weak_selected, exact_candidate],
    )

    assert report["status"] == "blocked"
    assert report["support_links"] == []
    blocker = report["literature_deficit_blockers"][0]
    assert blocker["code"] == "scholar_capability_binding_not_selected"
    assert blocker["matching_basis"] == "exact"
    assert blocker["capability_refs"] == ["capability:candidate"]


def test_construct_fallback_requires_an_exact_canonical_identifier() -> None:
    spec = _test_spec(concept_spine_refs=["concept:firm"])
    near_match = _test_binding(
        spec,
        capability_ref="capability:small-firm",
        construct_ref="construct:small_firm",
        exact=False,
    )
    report = build_scholar_capability_requirement_bindings(
        scholar_support_requirement_specs=[spec],
        capability_bindings=[near_match],
    )
    assert report["support_links"] == []
    assert report["literature_deficit_blockers"][0]["code"] == (
        "scholar_capability_binding_missing"
    )

    exact_match = _test_binding(
        spec,
        capability_ref="capability:firm",
        construct_ref="construct.firm",
        exact=False,
    )
    report = build_scholar_capability_requirement_bindings(
        scholar_support_requirement_specs=[spec],
        capability_bindings=[exact_match],
    )
    assert report["status"] == "pass"
    assert report["support_links"][0]["capability_ref"] == "capability:firm"


@pytest.mark.parametrize(
    "score",
    [
        _MISSING_SCORE,
        "not-a-number",
        float("nan"),
        float("inf"),
        float("-inf"),
        -0.01,
        1.01,
        True,
    ],
    ids=[
        "missing",
        "unparseable",
        "nan",
        "positive-infinity",
        "negative-infinity",
        "below-range",
        "above-range",
        "bool",
    ],
)
def test_missing_or_invalid_transport_score_limits_and_blocks_binding(score: object) -> None:
    spec = _test_spec()
    binding = _test_binding(spec, transport_score=score)
    report = build_scholar_capability_requirement_bindings(
        scholar_support_requirement_specs=[spec],
        capability_bindings=[binding],
    )

    assert report["status"] == "blocked"
    link = report["support_links"][0]
    assert link["support_status"] == "limited"
    assert link["authority_envelope_result"] == "limited"
    assert link["transport_score"] is None
    assert link["transport_score_state"] in {"missing", "invalid"}
    assert report["literature_deficit_blockers"][0]["code"] == (
        "scholar_capability_transport_score_unavailable"
    )


def test_valid_threshold_and_contested_controls_remain_visible_with_refs() -> None:
    spec = _test_spec()
    selected = _test_binding(
        spec,
        capability_ref="capability:selected",
        transport_score=0.5,
    )
    metadata = selected["metadata"]
    assert isinstance(metadata, dict)
    metadata["ac_skg_contested_edge_refs"] = ["ac_skg_contested:firm_survival"]
    selected["rejected_alternatives"] = [{"capability_ref": "capability:previously-rejected"}]
    candidate = _test_binding(
        spec,
        capability_ref="capability:candidate",
        status="candidate",
    )

    report = build_scholar_capability_requirement_bindings(
        scholar_support_requirement_specs=[spec],
        capability_bindings=[candidate, selected],
    )

    link = report["support_links"][0]
    assert report["status"] == "blocked"
    assert link["support_status"] == "limited"
    assert link["authority_envelope_result"] == "limited"
    assert link["transport_score"] == 0.5
    assert link["authority_degradation_reason"] == "contested_edge_review_required"
    assert link["ac_skg_contested_edge_refs"] == ["ac_skg_contested:firm_survival"]
    assert link["rejected_alternative_refs"] == [
        "capability:candidate",
        "capability:previously-rejected",
    ]
    assert link["rejected_alternatives"] == selected["rejected_alternatives"]
    contested_blocker = next(
        row
        for row in report["literature_deficit_blockers"]
        if row["code"] == "scholar_capability_contested_edge_review_required"
    )
    assert contested_blocker["severity"] == "fail"
    assert any(row.disposition == "blocked" for row in _scholar_pipeline_bindings(report))
    assert "claim_evidence_authority" in report["authority_boundary"]["may_not_use_for"]


def test_valid_uncontested_binding_reaches_pipeline_as_selected_not_authority() -> None:
    spec = _test_spec()
    report = build_scholar_capability_requirement_bindings(
        scholar_support_requirement_specs=[spec],
        capability_bindings=[_test_binding(spec, transport_score=0.8)],
    )

    pipeline_bindings = _scholar_pipeline_bindings(report)

    assert report["status"] == "pass"
    assert len(pipeline_bindings) == 1
    assert pipeline_bindings[0].disposition == "selected"
    assert pipeline_bindings[0].binding_kind == "literature"
    assert "claim_evidence_authority" in report["authority_boundary"]["may_not_use_for"]


@pytest.mark.parametrize(
    ("status", "authority_result", "satisfies_claim_evidence", "supported"),
    [
        ("selected_exact", "admissible", True, True),
        ("selected_derived", "admissible", True, True),
        ("selected_context_only", "admissible", True, False),
        ("selected_with_conflict_marker", "admissible", True, False),
        ("selected_proxy_with_limitation", "admissible", True, False),
        ("selected_simulation_only", "admissible", True, False),
        ("selected_future_status", "admissible", True, False),
        ("selected_exact", None, True, False),
        ("selected_exact", "admissible", None, False),
        ("selected_exact", "admissible", False, True),
    ],
)
def test_capability_authority_status_and_proof_gate_support_through_pipeline(
    status: str,
    authority_result: str | None,
    satisfies_claim_evidence: bool | None,
    supported: bool,
) -> None:
    spec = _test_spec()
    binding = _test_binding(spec, status=status)
    if authority_result is None:
        binding.pop("authority_envelope_result", None)
    else:
        binding["authority_envelope_result"] = authority_result
    if satisfies_claim_evidence is None:
        binding.pop("satisfies_claim_evidence", None)
    else:
        binding["satisfies_claim_evidence"] = satisfies_claim_evidence

    report = build_scholar_capability_requirement_bindings(
        scholar_support_requirement_specs=[spec],
        capability_bindings=[binding],
    )
    pipeline_bindings = _scholar_pipeline_bindings(report)

    assert len(pipeline_bindings) == 1
    assert pipeline_bindings[0].disposition == ("selected" if supported else "blocked")
    if supported:
        assert report["status"] == "pass"
        assert report["support_links"][0]["support_status"] == "supported"
        link = report["support_links"][0]
        assert link["authority_envelope_result"] == "advisory"
        assert link["capability_satisfies_claim_evidence"] is satisfies_claim_evidence
    else:
        assert report["status"] == "blocked"
        if status == "selected_future_status":
            assert report["support_links"] == []
            assert report["literature_deficit_blockers"][0]["code"] == (
                "scholar_capability_binding_not_selected"
            )
        else:
            link = report["support_links"][0]
            assert link["support_status"] == "limited"
            assert link["authority_envelope_result"] == "limited"
            assert any(
                row["code"] == "scholar_capability_authority_not_admissible"
                for row in report["literature_deficit_blockers"]
            )
    assert "claim_evidence_authority" in report["authority_boundary"]["may_not_use_for"]


@pytest.mark.parametrize(
    ("foreign_field", "foreign_value"),
    [
        ("requirement_id", "scholar-support:other-run:claim.other"),
        ("claim_id", "claim.other"),
        ("target_claim_ids", ["claim.other"]),
    ],
)
def test_explicit_foreign_scope_prevents_construct_fallback(
    foreign_field: str,
    foreign_value: object,
) -> None:
    spec = _test_spec()
    binding = _test_binding(spec, exact=False)
    binding[foreign_field] = foreign_value

    report = build_scholar_capability_requirement_bindings(
        scholar_support_requirement_specs=[spec],
        capability_bindings=[binding],
    )

    assert report["status"] == "blocked"
    assert report["support_links"] == []
    assert report["literature_deficit_blockers"][0]["code"] == (
        "scholar_capability_binding_missing"
    )


def test_conflicting_requirement_and_claim_ids_block_without_construct_bypass() -> None:
    spec = _test_spec()
    requirement_claim_conflict = _test_binding(spec, exact=False)
    requirement_claim_conflict["requirement_id"] = spec.requirement_id
    requirement_claim_conflict["claim_id"] = "claim.other"
    claim_requirement_conflict = _test_binding(spec, exact=False)
    claim_requirement_conflict["requirement_id"] = "scholar-support:other-run:claim.other"
    claim_requirement_conflict["target_claim_ids"] = [spec.claim_id]

    for binding in (requirement_claim_conflict, claim_requirement_conflict):
        report = build_scholar_capability_requirement_bindings(
            scholar_support_requirement_specs=[spec],
            capability_bindings=[binding],
        )
        assert report["status"] == "blocked"
        assert report["support_links"] == []
        assert report["literature_deficit_blockers"][0]["code"] == (
            "scholar_capability_binding_scope_conflict"
        )


def test_transport_score_without_provenance_stays_limited() -> None:
    spec = _test_spec()
    binding = _test_binding(spec, transport_score=0.9)
    metadata = binding["metadata"]
    assert isinstance(metadata, dict)
    metadata.pop("ac_skg_transport_score_refs")

    report = build_scholar_capability_requirement_bindings(
        scholar_support_requirement_specs=[spec],
        capability_bindings=[binding],
    )

    assert report["status"] == "blocked"
    link = report["support_links"][0]
    assert link["transport_score"] == 0.9
    assert link["transport_score_state"] == "provenance_missing"
    assert link["support_status"] == "limited"
    assert report["literature_deficit_blockers"][0]["code"] == (
        "scholar_capability_transport_score_provenance_missing"
    )
    assert _scholar_pipeline_bindings(report)[0].disposition == "blocked"


def test_invalid_metadata_transport_score_cannot_fall_back_to_top_level() -> None:
    spec = _test_spec()
    binding = _test_binding(spec, transport_score="not-a-score")
    binding["transport_score"] = 0.9

    report = build_scholar_capability_requirement_bindings(
        scholar_support_requirement_specs=[spec],
        capability_bindings=[binding],
    )

    assert report["status"] == "blocked"
    assert report["support_links"][0]["transport_score"] is None
    assert report["support_links"][0]["transport_score_state"] == "invalid"


def test_top_level_transport_score_remains_supported_when_provenanced() -> None:
    spec = _test_spec()
    binding = _test_binding(spec, transport_score=_MISSING_SCORE)
    binding["transport_score"] = 0.8

    report = build_scholar_capability_requirement_bindings(
        scholar_support_requirement_specs=[spec],
        capability_bindings=[binding],
    )

    assert report["status"] == "pass"
    assert report["support_links"][0]["transport_score"] == 0.8


@pytest.mark.parametrize(
    "override",
    [
        {"evidence_mode": "context_only"},
        {"modality": ["scholar_claim", "observational"]},
        {"satisfies_claim_evidence": "false"},
        {"satisfies_claim_evidence": 0},
    ],
)
def test_unattested_mixed_capability_is_not_scholar_only_support(
    override: dict[str, object],
) -> None:
    spec = _test_spec()
    binding = {**_test_binding(spec), "satisfies_claim_evidence": False, **override}
    report = build_scholar_capability_requirement_bindings(
        scholar_support_requirement_specs=[spec],
        capability_bindings=[binding],
    )
    assert report["status"] == "blocked"
    assert (
        report["support_links"][0]["authority_degradation_reason"] == "claim_evidence_not_satisfied"
    )
    assert _scholar_pipeline_bindings(report)[0].disposition == "blocked"
