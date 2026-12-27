"""Build the existing adjudicated, synthetic source used by authored N4 tests."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import tests._helpers.academic_claim_evidence as claim_adjudication_fixture
from polisyos.core.artifacts import FileSystemCAS
from polisyos.data_forge.domains.academic.batch.admitted_claim_adjudications import (
    load_verified_claim_adjudication_rows,
)
from polisyos.data_forge.domains.academic.batch.article_extractor import _to_work_record
from polisyos.data_forge.domains.academic.batch.claim_adjudication_verifier import (
    selected_artifact_ref_for_input,
)
from polisyos.data_forge.domains.academic.batch.claim_adjudicator import (
    materialize_claim_adjudication_result,
    produce_claim_adjudication_input,
    validate_claim_adjudication_input_batch,
)
from polisyos.data_forge.domains.academic.batch.config import AcademicBatchConfig
from polisyos.data_forge.domains.academic.batch.graph_builder import build_graph
from polisyos.data_forge.domains.academic.knowledge.types import EstimateCandidate
from polisyos.ir.analytics.literature import (
    ArticleExtractionResult,
    CausalClaim,
    CausalDirection,
    ClaimExplicitness,
    ClaimType,
    DesignFamily,
    EvidenceSpan,
)
from polisyos.scientist.methods.autotune import ChampionRegistry
from tests._helpers.candidate_cycle_source_profile import (
    CandidateCycleSubstrateRouteInputs,
    build_candidate_cycle_substrate_route_inputs,
)
from tests._helpers.controlled_candidate_profile import (
    ControlledSKGSourceSelection,
    _capture_controlled_skg_source,
)


def build_original_capture_candidate_source_root(
    root: Path,
) -> CandidateCycleSubstrateRouteInputs:
    """Build the exact source-root profile used for the recorded N4 capture."""
    return build_candidate_cycle_substrate_route_inputs(
        root,
        include_owner_slot_manifest=True,
        owner_knob_dictionary={
            "tax_relief_rate": {
                "default": 0.1,
                "type": "float",
                "min": 0.0,
                "max": 0.5,
                "mechanism_id": "tax_relief_rate",
                "param_path": "params.rate",
            },
            "procurement_shock_intensity": {
                "default": 0.1,
                "type": "float",
                "min": -1.0,
                "max": 1.0,
                "mechanism_id": "procurement_shock_intensity",
                "param_path": "params.intensity",
            },
        },
    )


def build_original_capture_candidate_skg_source(
    source_root: Path,
) -> ControlledSKGSourceSelection:
    """Adjudicate and bind the existing two synthetic candidate-only relations."""
    source_root.mkdir(parents=True, exist_ok=True)
    article = ArticleExtractionResult(
        openalex_id="W-ORIGINAL-SECOND-CAPTURE-CANDIDATE-FIXTURE",
        title="Synthetic N4 candidate relation fixture",
        methodology="Synthetic, test-only relations; no external authority is asserted.",
        causal_claims=[
            CausalClaim(
                claim_id="n4_tax_rate_to_public_balance",
                source_basis="fulltext",
                claim_extraction_confidence=0.9,
                cause_variable="global.tax_rate",
                effect_variable="government.balance",
                direction=CausalDirection.POSITIVE,
                claim_text="Synthetic fixture link from global tax rate to public balance.",
                claim_type=ClaimType.CAUSAL_ASSERTION,
                claim_explicitness=ClaimExplicitness.EXPLICIT,
                design_family_hint=DesignFamily.RCT,
                supporting_spans=[EvidenceSpan(text="Synthetic candidate-only relation fixture.")],
                method_spans=[EvidenceSpan(text="Controlled synthetic test method.")],
            ),
            CausalClaim(
                claim_id="n4_distress_to_output",
                source_basis="fulltext",
                claim_extraction_confidence=0.9,
                cause_variable="cells.distress_score",
                effect_variable="cells.output",
                direction=CausalDirection.NEGATIVE,
                claim_text="Synthetic fixture link from cell distress to cell output.",
                claim_type=ClaimType.CAUSAL_ASSERTION,
                claim_explicitness=ClaimExplicitness.EXPLICIT,
                design_family_hint=DesignFamily.RCT,
                supporting_spans=[EvidenceSpan(text="Synthetic candidate-only relation fixture.")],
                method_spans=[EvidenceSpan(text="Controlled synthetic test method.")],
            ),
        ],
        extraction_model="controlled-fixture-v1",
        extraction_timestamp="2026-12-17T00:00:00+00:00",
        extraction_confidence=0.9,
    )
    config = AcademicBatchConfig(snapshot_root=source_root / "claim-adjudication")
    config.article_extraction_results_path.parent.mkdir(parents=True, exist_ok=True)
    config.article_extraction_results_path.write_text(
        article.model_dump_json() + "\n",
        encoding="utf-8",
    )
    config.merged_records_path.parent.mkdir(parents=True, exist_ok=True)
    config.merged_records_path.write_text(
        json.dumps(
            {
                "id": article.openalex_id,
                "publication_status_events": [
                    {
                        "event_id": "authored-n4-fixture-publication-status",
                        "event_type": "active",
                        "effective_at": "2026-12-17T00:00:00+00:00",
                        "source_ref": "synthetic://authored-n4/publication-status",
                    }
                ],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n",
        encoding="utf-8",
    )
    store = FileSystemCAS(config.claim_adjudication_cas_root)
    raw_ref = produce_claim_adjudication_input(config, store=store)
    raw_batch = validate_claim_adjudication_input_batch(store, raw_ref)
    if raw_batch.retraction_artifact_ref is None:
        raise AssertionError("original_capture_synthetic_claim_status_source_missing")
    if {item.claim_id for item in raw_batch.items} != {
        claim.claim_id for claim in article.causal_claims
    }:
        raise AssertionError("original_capture_synthetic_claim_publication_status_not_active")
    registry = ChampionRegistry(root=config.claim_adjudication_registry_root, store=store)
    # Fixed fixture key keeps the admitted synthetic source reproducible; it is not authority.
    fixed_key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex("5f" * 32))
    with patch.object(
        claim_adjudication_fixture,
        "Ed25519PrivateKey",
        SimpleNamespace(generate=lambda: fixed_key),
    ):
        evidence = claim_adjudication_fixture.evidence_fixture(
            store,
            registry,
            config.claim_adjudication_registry_root,
            raw_ref,
            positive=True,
            candidate_note="synthetic candidate-only relation evidence",
        )
    result_ref = claim_adjudication_fixture.persist_batch(evidence)
    selected_inputs = {
        edge.role: selected_artifact_ref_for_input(store, edge)
        for edge in store.get_manifest(result_ref).inputs
    }
    if set(selected_inputs) != {
        "raw_input",
        "candidate",
        "evaluation",
        "evaluation_receipt",
        "execution_receipt",
        "benchmark_suite",
    }:
        raise AssertionError("original_capture_synthetic_claim_inputs_incomplete")
    if (
        selected_inputs["candidate"] != evidence.candidate_ref
        or selected_inputs["evaluation"] != evidence.evaluation_ref
        or selected_inputs["benchmark_suite"] != evidence.suite_ref
    ):
        raise AssertionError("original_capture_synthetic_claim_inputs_mismatch")
    materialize_claim_adjudication_result(
        config,
        result_ref,
        store=store,
        verifier=evidence.verifier,
    )
    admitted_rows = load_verified_claim_adjudication_rows(
        config,
        verifier=evidence.verifier,
    )
    work_record = _to_work_record(
        result=article,
        raw_work={},
        topic_ids=[],
        topic_display_names=[],
        run_id="original-second-capture-candidate-fixture",
        pass_name="fulltext",  # noqa: S106 - pipeline stage name, not a credential.
    )
    metadata = dict(work_record.metadata)
    metadata.update(
        {
            "synthetic": True,
            "fixture_scope": "original_second_capture_candidate_relations_only",
        }
    )
    selected_slots = (
        "global.tax_rate",
        "government.balance",
        "cells.distress_score",
        "cells.output",
        "cells.employment",
        "agents.access_to_credit",
        "agents.income",
        "agents.reported_income",
    )
    work_record = work_record.model_copy(
        update={
            "metadata": metadata,
            "estimates": [
                EstimateCandidate(
                    value=0.0,
                    pattern_name="controlled_candidate_variable_identity",
                    variable_hint=slot,
                )
                for slot in selected_slots
            ],
        }
    )
    db_path = source_root / "academic-skg.duckdb"
    build_graph(
        records=(work_record,),
        db_path=db_path,
        admitted_claim_adjudications=admitted_rows,
    )
    return _capture_controlled_skg_source(db_path)


def build_original_capture_candidate_source(
    root: Path,
) -> tuple[CandidateCycleSubstrateRouteInputs, ControlledSKGSourceSelection]:
    """Build the root profile and independently captured selected SKG source."""
    source_inputs = build_original_capture_candidate_source_root(root)
    selected_source = build_original_capture_candidate_skg_source(source_inputs.root)
    return source_inputs, selected_source
