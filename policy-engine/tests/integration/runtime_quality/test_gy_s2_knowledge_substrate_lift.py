"""GY-S2 runtime lift checks against the real L2/L3 knowledge stores."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from polisyos.data_forge.domains.academic.knowledge.skg_query import SKGQuery
from polisyos.data_forge.read_api.legal import LegalSourceRelationVerificationMissingError
from polisyos.lex.knowledge.store import LegalKnowledgeStore
from polisyos.runtime.quality.substrate_registry import (
    SubstrateLayer,
    build_substrate_registry_from_existing_catalogs,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
L2_DB = (
    REPO_ROOT
    / "production_data/policyos_academic_runtime_slim_20260411T112032Z"
    / "academic/graph/scholar_knowledge.duckdb"
)
L3_DB = (
    REPO_ROOT
    / "production_data/lex/lex-amendment-only-optimized-20260501-v3"
    / "finalize/lex_knowledge_graph.duckdb"
)


L2_ESTIMATE_ID = "179aff173ec40e640b535514"
L2_EDGE_ID = "06fb46cd681818bc52d1cc01"
L2_CONTESTED_EDGE_ID = "aa4d86b83f216207989339f6"
L3_THRESHOLD_ID = "a5429abb6621acb11ed10b20"
L3_AMENDMENT_ID = "17bd5016053d883db190603c"
L3_YEAR_GTE_THRESHOLD_ID = "0017d256e4c232f4e4831c6e"
L3_DAY_LTE_THRESHOLD_ID = "72d0367ea085795e811da112"
L3_CURRENCY_EQ_THRESHOLD_ID = "019cab2db39f0f14b0051ed5"
L3_LINEAGE_DOC_FAMILY_ID = "05640c577d76bebf85"
L3_LINEAGE_OLD_THRESHOLD_ID = "2a516f4ad0a279af6cbc19cd"
L3_SUPERSEDED_THRESHOLD_ID = "9d73aecb2a07e040897f34bf"

# Preserve every former real-row query as an unreviewed-candidate case. Signed
# controlled positive consumer coverage remains in the reviewed-threshold unit
# tests; the real graph below is not promoted to authority by these inputs.
L3_THRESHOLD_CASES = (
    (L3_THRESHOLD_ID, 24.0, "percent", "25 percent"),
    (L3_THRESHOLD_ID, 0.24, "ratio", "25 percent"),
    (L3_THRESHOLD_ID, 26.0, "percent", "25 percent"),
    (L3_THRESHOLD_ID, None, "percent", "25 percent"),
    (L3_THRESHOLD_ID, 24.0, "percent", "completely different scope"),
    (L3_YEAR_GTE_THRESHOLD_ID, 22.0, "year", "неодружені діти віком до 21 року"),
    (L3_YEAR_GTE_THRESHOLD_ID, 20.0, "year", "неодружені діти віком до 21 року"),
    (L3_DAY_LTE_THRESHOLD_ID, 179.0, "днів", "строк продовження не більше 180 днів"),
    (L3_DAY_LTE_THRESHOLD_ID, 181.0, "днів", "строк продовження не більше 180 днів"),
    (
        L3_CURRENCY_EQ_THRESHOLD_ID,
        8800.0,
        "грн",
        "максимальна інтервенційна ціна (з урахуванням податку на додану "
        "вартість) на цукор-пісок (буряковий)",
    ),
    (L3_DAY_LTE_THRESHOLD_ID, 179.0, "грн", "строк продовження не більше 180 днів"),
)
L3_THRESHOLD_CASE_IDS = (
    "percent-admitted",
    "ratio-normalized-admitted",
    "percent-threshold-violated",
    "missing-candidate-bound",
    "different-population-not-applicable",
    "year-admitted",
    "year-threshold-violated",
    "days-admitted",
    "days-threshold-violated",
    "currency-admitted",
    "incompatible-unit-blocked",
)


def test_l2_parameter_estimate_lowers_to_interval_value_outer_set() -> None:
    query = SKGQuery(L2_DB, L2_DB.parent)

    value_set = query.parameter_estimate_value_outer_set(
        estimate_id=L2_ESTIMATE_ID,
        world_model_record_ref="repo://architecture/policy_design_case/layer3_gy_world_model_record_contract.json",
        epoch="skg:1",
    )
    lower_trust = query.parameter_estimate_value_outer_set(
        estimate_id=L2_ESTIMATE_ID,
        world_model_record_ref="repo://architecture/policy_design_case/layer3_gy_world_model_record_contract.json",
        epoch="skg:1",
        trust_score_override=0.12,
    )

    assert value_set.representation == "interval_box"
    assert value_set.lower[0] < value_set.upper[0]
    assert value_set.width[0] > 0.0
    assert value_set.identification_status != "point"
    assert value_set.data_trust.effective_score > lower_trust.data_trust.effective_score
    assert value_set.promotion_decision().capped_decision_grade != (
        lower_trust.promotion_decision().capped_decision_grade
    )
    assert "l2_design_tier:" in " ".join(value_set.assumptions)


def test_l2_transport_and_contested_edges_lower_to_bounded_nonpoint_sets() -> None:
    """The pinned historical layer must no longer size or populate these bounds."""
    query = SKGQuery(L2_DB, L2_DB.parent)
    try:
        declaration = query.confidence_layer_vintage(L2_DB)
        assert declaration is not None
        assert declaration.claim_evidence_axis == "absent"
        source = query.parameter_estimate_value_outer_set(
            estimate_id=L2_ESTIMATE_ID,
            world_model_record_ref="repo://architecture/policy_design_case/layer3_gy_world_model_record_contract.json",
            epoch="skg:1",
        )
        for context_id in ("UA", "ZZ_WRONG_SCOPE"):
            with pytest.raises(ValueError, match="not_reproducible_under_current_rule"):
                query.transport_value_outer_set(
                    source, edge_id=L2_EDGE_ID, target_context_id=context_id
                )
        with pytest.raises(ValueError, match="not_reproducible_under_current_rule"):
            query.untransported_value_outer_set(
                source, edge_id=L2_EDGE_ID, target_context_id="UA", reason="transport_unavailable"
            )
        with pytest.raises(ValueError, match="not_reproducible_under_current_rule"):
            query.contested_edge_value_outer_set(
                contested_edge_id=L2_CONTESTED_EDGE_ID,
                world_model_record_ref="repo://architecture/policy_design_case/layer3_gy_world_model_record_contract.json",
                epoch="skg:1",
            )
    finally:
        query.close()


def test_l2_grounding_resolves_content_and_fails_closed_for_unrelated_query() -> None:
    """A matching name or scope cannot admit this snapshot's historical confidence."""
    query = SKGQuery(L2_DB, L2_DB.parent)
    try:
        for cause, effect, scope in (
            ("agriculture.fertilizer_use", "agriculture.food_nutritional_quality", "UA"),
            ("astronomy.star_brightness", "agriculture.food_nutritional_quality", "UA"),
            (
                "agriculture.fertilizer_use",
                "agriculture.food_nutritional_quality",
                "ZZ_WRONG_SCOPE",
            ),
            ("agriculture.organic_fertilizer_system", "agriculture.crop_yield", "UA"),
        ):
            with pytest.raises(ValueError, match="not_reproducible_under_current_rule"):
                query.resolve_grounded_causal_prior(
                    cause=cause,
                    effect=effect,
                    estimand="directional_effect",
                    scope_context_id=scope,
                    required_skg_version_id=1,
                )
    finally:
        query.close()


def _assert_unreviewed_legal_source_refusal(
    error: LegalSourceRelationVerificationMissingError,
) -> None:
    assert error.refusal.to_payload() == {
        "code": "legal_source_relation_verification_not_established",
        "status": "verification_missing",
    }


@pytest.mark.parametrize(
    ("threshold_id", "candidate_value", "candidate_unit", "applies_to"),
    L3_THRESHOLD_CASES,
    ids=L3_THRESHOLD_CASE_IDS,
)
def test_l3_unreviewed_real_thresholds_refuse_numeric_authority(
    threshold_id: str,
    candidate_value: float | None,
    candidate_unit: str,
    applies_to: str,
) -> None:
    """Real graph rows remain candidates until a scoped source review is supplied."""
    store = LegalKnowledgeStore(L3_DB, L3_DB.parent)
    try:
        with pytest.raises(LegalSourceRelationVerificationMissingError) as exc_info:
            store.evaluate_rule_threshold(
                threshold_id=threshold_id,
                candidate_value=candidate_value,
                candidate_unit=candidate_unit,
                applies_to=applies_to,
            )
        _assert_unreviewed_legal_source_refusal(exc_info.value)
    finally:
        store.close()


def test_l3_real_amendment_without_target_anchor_remains_blocked() -> None:
    store = LegalKnowledgeStore(L3_DB, L3_DB.parent)
    try:
        before = store.resolve_amendment_temporal_competence(
            amendment_id=L3_AMENDMENT_ID,
            as_of="2016-12-31",
        )
        after = store.resolve_amendment_temporal_competence(
            amendment_id=L3_AMENDMENT_ID,
            as_of="2017-01-02",
        )

        assert (before.status, before.reason) == ("blocked", "amendment_unresolved")
        assert (after.status, after.reason) == ("blocked", "amendment_unresolved")

        # Candidate threshold rows cannot establish old, current, or superseded
        # legal authority until their source relations have independent review.
        with pytest.raises(LegalSourceRelationVerificationMissingError) as old_exc_info:
            store.resolve_threshold_temporal_competence(
                threshold_id=L3_LINEAGE_OLD_THRESHOLD_ID,
                as_of="2000-01-01",
            )
        _assert_unreviewed_legal_source_refusal(old_exc_info.value)

        with pytest.raises(LegalSourceRelationVerificationMissingError) as current_exc_info:
            store.resolve_rule_threshold(
                metric="днів",
                doc_family_id=L3_LINEAGE_DOC_FAMILY_ID,
                as_of="2021-12-01",
            )
        _assert_unreviewed_legal_source_refusal(current_exc_info.value)

        with pytest.raises(LegalSourceRelationVerificationMissingError) as stale_exc_info:
            store.resolve_threshold_temporal_competence(
                threshold_id=L3_SUPERSEDED_THRESHOLD_ID,
                as_of="2036-12-31",
            )
        _assert_unreviewed_legal_source_refusal(stale_exc_info.value)
    finally:
        store.close()


def test_l3_controlled_amendment_dates_keep_half_open_temporal_windows(
    tmp_path: Path,
) -> None:
    """Verify date-boundary behavior on explicitly controlled source rows."""
    db_path = tmp_path / "controlled-amendments.duckdb"
    with duckdb.connect(str(db_path)) as connection:
        connection.execute(
            """
            CREATE TABLE lex_amendments (
                amendment_id VARCHAR,
                amendment_type VARCHAR,
                effective_from DATE,
                amended_doc_id VARCHAR,
                target_anchor VARCHAR
            )
            """
        )
        connection.executemany(
            "INSERT INTO lex_amendments VALUES (?, 'changes', ?, ?, ?)",
            [
                ("controlled-current", "2017-01-01", "law-a", "article-1"),
                ("controlled-next", "2018-01-01", "law-a", "article-1"),
            ],
        )

    store = LegalKnowledgeStore(db_path=db_path, index_dir=tmp_path)
    try:
        before = store.resolve_amendment_temporal_competence(
            amendment_id="controlled-current",
            as_of="2016-12-31",
        )
        at_start = store.resolve_amendment_temporal_competence(
            amendment_id="controlled-current",
            as_of="2017-01-01",
        )
        inside = store.resolve_amendment_temporal_competence(
            amendment_id="controlled-current",
            as_of="2017-01-02",
        )
        at_successor = store.resolve_amendment_temporal_competence(
            amendment_id="controlled-current",
            as_of="2018-01-01",
        )
    finally:
        store.close()

    assert (before.status, before.reason, before.effective_from) == (
        "not_yet_in_force",
        "as_of_before_effective_from",
        "2017-01-01",
    )
    for current in (at_start, inside):
        assert (
            current.status,
            current.reason,
            current.effective_from,
            current.effective_to,
        ) == ("in_force", "amendment_in_force", "2017-01-01", "2018-01-01")
    assert (at_successor.status, at_successor.reason, at_successor.stale_after) == (
        "stale",
        "superseded_by_later_amendment",
        "2018-01-01",
    )


def test_s0_registers_l2_and_l3_real_knowledge_substrates() -> None:
    registry = build_substrate_registry_from_existing_catalogs(REPO_ROOT)

    l2 = registry.resolve(
        source_id="l2_scholar_kg:scholar_knowledge.duckdb",
        family_id="l2_scholar_kg_causal_priors_transport",
        layer=SubstrateLayer.L2,
    )[0]
    l3 = registry.resolve(
        source_id="l3_lex_kg:lex_knowledge_graph.duckdb",
        family_id="l3_lex_kg_admissibility_obligations",
        layer=SubstrateLayer.L3,
    )[0]

    assert l2.coverage.coverage_dimensions["table_counts"]["ac_parameter_estimates"] > 0
    assert l2.coverage.coverage_dimensions["table_counts"]["ac_skg_transport_scores"] > 0
    assert l3.coverage.coverage_dimensions["table_counts"]["lex_rule_thresholds"] > 0
    assert l3.coverage.coverage_dimensions["table_counts"]["lex_amendments"] > 0
    assert l2.snapshot_id.startswith("l2_scholar_kg_causal_priors_transport:sha256:")
    assert l3.snapshot_id.startswith("l3_lex_kg_admissibility_obligations:sha256:")
