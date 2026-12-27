"""Exercise real N4 calls and replay their distinct outputs with a fresh N6 reader."""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from polisyos.core import artifacts, canon
from polisyos.ir.governance import ParameterSpec, SelectorAll, SelectorNot
from polisyos.ir.trinity import TrinityBundle
from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality import candidate_mechanism_registry as candidate_registry
from polisyos.runtime.quality.candidate_mechanism_registry import (
    CandidateMechanism,
    CandidateMechanismRegistryPage,
    CandidateMechanismRegistryRead,
    execute_candidate_mechanism_registry,
    page_candidate_mechanism_registry,
    read_candidate_mechanism_registry,
    read_candidate_mechanism_registry_page,
)
from polisyos.runtime.quality.generation_source import GenerationSourceRepository
from polisyos.runtime.quality.temporal_policy_baseline import (
    TemporalPolicyBaselineRead,
    read_temporal_policy_baseline,
)
from tests._helpers.candidate_mechanism_registry import (
    CandidateMechanismCase,
    build_candidate_mechanism_case,
    district_funding_action,
    district_funding_policy,
)
from tests._helpers.controlled_candidate_profile import (
    ControlledCandidateGateway,
    SyntheticCandidateProviderProfile,
    _controlled_procurement_recording,
    synthetic_controlled_candidate_provider_profile,
)
from tests._helpers.generic_n4_served_replay import (
    _ORIGINAL_SECOND_CAPTURE_RECORDING_ID,
    REPO_ROOT,
    _replace_recording_response_payload,
)
from tools.quality.validation import check_layer3_gy_design_generation_contract as n4_contract

if TYPE_CHECKING:
    from polisyos.runtime.quality.candidate_mechanism_registry import (
        CandidateMechanismRegistryRequest,
    )


# Production N6 reads one bounded verified registry; aggregation stays a page-path test.
def _collect_verified_registry_pages(
    registry: CandidateMechanismRegistryRead,
    pages: Iterable[CandidateMechanismRegistryPage | None],
) -> tuple[CandidateMechanism, ...]:
    """Check page-chain bytes against one exact CAS registry readback."""
    if type(registry) is not CandidateMechanismRegistryRead:
        raise ValueError("candidate_registry_exact_read_required")
    missing = object()
    iterator = iter(pages)
    page = next(iterator, missing)
    if page is missing:
        raise ValueError("candidate_registry_page_chain_empty")
    if type(page) is not CandidateMechanismRegistryPage or page.offset != 0:
        raise ValueError("candidate_registry_page_chain_must_start_at_zero")
    identity = (
        artifacts.artifact_ref_identity_key(registry.registry_ref),
        registry.execution_key,
        registry.candidate_set_digest,
        registry.candidate_count,
        page.page_size,
    )
    expected_offset = 0
    while True:
        if type(page) is not CandidateMechanismRegistryPage:
            raise ValueError("candidate_registry_page_type_mismatch")
        actual_identity = (
            artifacts.artifact_ref_identity_key(page.registry_ref),
            page.execution_key,
            page.candidate_set_digest,
            page.candidate_count,
            page.page_size,
        )
        if actual_identity != identity:
            raise ValueError("candidate_registry_page_scope_mismatch")
        if page.offset != expected_offset:
            raise ValueError("candidate_registry_page_offset_mismatch")
        end_offset = expected_offset + len(page.candidates)
        if len(page.candidates) > page.page_size or end_offset > registry.candidate_count:
            raise ValueError("candidate_registry_page_boundary_mismatch")
        if page.candidates != registry.candidates[expected_offset:end_offset]:
            raise ValueError("candidate_registry_page_content_mismatch")
        expected_next = end_offset if end_offset < registry.candidate_count else None
        if page.next_offset != expected_next:
            raise ValueError("candidate_registry_page_boundary_mismatch")
        expected_offset = end_offset
        if page.next_offset is None:
            if expected_offset != registry.candidate_count:
                raise ValueError("candidate_registry_page_chain_incomplete")
            if next(iterator, missing) is not missing:
                raise ValueError("candidate_registry_page_after_terminal")
            return registry.candidates
        if not page.candidates:
            raise ValueError("candidate_registry_page_chain_stalled")
        page = next(iterator, missing)
        if page is missing:
            raise ValueError("candidate_registry_page_chain_incomplete")


def _persist_model_fixture(
    case: CandidateMechanismCase, path: Path
) -> tuple[dict[str, Any], SyntheticCandidateProviderProfile]:
    parent = next(
        item
        for item in n4_contract._load_recordings(REPO_ROOT)
        if item.get("recording_id") == _ORIGINAL_SECOND_CAPTURE_RECORDING_ID
    )
    controlled = _controlled_procurement_recording(parent, outcome_variable="agents.income")
    invalid = district_funding_action("fantasy_metric", rate=".81").model_copy(
        update={"measurement_expectations": {"metric_id": "instant_happiness_index"}}
    )
    fresh = district_funding_action("causally_distinct", operator="income_tax", rate=".20")
    policy = district_funding_policy("controlled_proposals", fresh, invalid)
    formalization = TrinityBundle(
        problem_frame=case.frame,
        policy_spec=policy,
        model_spec=case.model,
    ).model_dump(mode="json")
    draft = {
        "draft_id": "district_access_fiscal_paths",
        "problem_frame_ref": case.problem.design_problem_id,
        "narrative": "Compare an income-tax path with the existing funding lever.",
        "interventions": [
            {
                "name": "Candidate income-tax adjustment",
                "mechanism_type": "income_tax",
                "description": "Change one resident's income and the public balance.",
                "target": {"kind": "predicate", "field": "id", "operator": "==", "value": 0},
                "target_population_type": "resident",
                "target_region_ids": ["north"],
                "parameters": {"rate": "0.20", "target_world_slot": "agents.income"},
                "rationale": "Test its distinct reported-income pathway in the selected world.",
            },
            {
                "name": "Candidate subsidy adjustment",
                "mechanism_type": "tax_subsidy",
                "description": "Claim a change in an instant happiness index.",
                "target": {"kind": "predicate", "field": "id", "operator": "==", "value": 0},
                "target_population_type": "resident",
                "target_region_ids": ["north"],
                "parameters": {"rate": "0.81", "target_world_slot": "agents.income"},
                "measurement_expectations": {"metric_id": "instant_happiness_index"},
                "rationale": "Candidate measurement claim for verification.",
            },
        ],
        "rationale": "Check the policy's causal pathway and measurement before evaluating outcomes.",
        "alternatives_considered": ["Retain the selected current baseline"],
        "confidence": 0.8,
    }
    critique = {
        "report_id": "district_access_fiscal_review",
        "verdict": "NEEDS_REVISION",
        "issues": [],
        "alignment_score": 0.7,
        "completeness_score": 0.7,
        "overall_quality": 0.7,
        "reflexion_hint": "Resolve each proposal's measurement against the selected framing.",
    }
    for index, payload in (
        (0, draft),
        (1, {"findings": [], "confidence_adjustment": 0}),
        (8, formalization),
        (9, critique),
    ):
        _replace_recording_response_payload(controlled, response_index=index, payload=payload)
    controlled.pop("recording_content_hash")
    control_id = (
        "synthetic_l07_registry_"
        + gy_content_hash([row["raw_response_hash"] for row in controlled["responses"]])[7:27]
    )
    controlled.update(recording_id=control_id, fixture_id=control_id)
    controlled["recording_content_hash"] = gy_content_hash(controlled)
    return controlled, synthetic_controlled_candidate_provider_profile(
        parent,
        controlled,
        problem=case.problem,
        evidence_root=path / "model-wire",
    )


def _cli(
    case: CandidateMechanismCase,
    output: Path,
    *,
    ref: artifacts.ArtifactRef | None = None,
    request: CandidateMechanismRegistryRequest | None = None,
) -> CandidateMechanismRegistryRead:
    source = ref or request
    assert source is not None and (ref is None or request is None)
    source_path = output.with_suffix(".ref.json" if ref else ".request.json")
    trust_path = output.with_suffix(".trust.json")
    source_path.write_text(source.model_dump_json(), encoding="utf-8")
    trust_path.write_text(case.trust.model_dump_json(), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "tools.ops_runners.runtime_cli",
            "scientist",
            "generate-policy-candidates",
            "--cas-root",
            str(case.store.root),
            "--trust",
            str(trust_path),
            "--read" if ref else "--request",
            str(source_path),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    output.write_text(result.stdout, encoding="utf-8")
    return CandidateMechanismRegistryRead.model_validate_json(result.stdout)


@pytest.mark.integration
def test_served_n4_registry_keeps_semantic_mechanisms_and_producer_ancestry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_baseline = os.environ.get("POLISYOS_L07_RETAINED_BASELINE")
    case = build_candidate_mechanism_case(
        tmp_path,
        retained_baseline=Path(raw_baseline) if raw_baseline else None,
    )
    aliases = tuple(
        case.persist_grammar(
            district_funding_policy(
                f"rewrite_{i}", district_funding_action(f"renamed_{i}")
            ).model_copy(update={"description": f"Equivalent wording number {i}."})
        )
        for i in range(10)
    )
    other_target = case.persist_grammar(
        district_funding_policy(
            "fund_priority_recipient",
            district_funding_action("priority_recipient", target=1),
        )
    )
    funding = district_funding_action("provide", priority=1)
    tax = district_funding_action(
        "recover", operator="income_tax", slot="government.balance", priority=2
    )
    ordered_ab = case.persist_grammar(
        district_funding_policy("forward_order", funding, tax).model_copy(
            update={"schema_version": "1.1"}
        )
    )
    ordered_ba = case.persist_grammar(
        district_funding_policy(
            "reverse_order",
            tax.model_copy(update={"priority": 1}),
            funding.model_copy(update={"priority": 2}),
        ).model_copy(update={"schema_version": "1.1"})
    )
    ordered_ab_alias = case.persist_grammar(
        district_funding_policy("same_order_rearranged", tax, funding).model_copy(
            update={"schema_version": "1.1"}
        )
    )
    request = case.request.model_copy(
        update={
            "grammar_refs": (
                *case.request.grammar_refs,
                *aliases,
                other_target,
                ordered_ab,
                ordered_ba,
                ordered_ab_alias,
            )
        }
    )
    # Independent expected set: funding the default selector, funding a different
    # selector, and both explicit two-step orderings. No model count is asserted
    # until its real call goes through the selected adapter.
    expected = {
        (("tax_subsidy", "agents.income", "0"),),
        (("tax_subsidy", "agents.income", "1"),),
        (
            ("tax_subsidy", "agents.income", "0"),
            ("income_tax", "government.balance", "0"),
        ),
        (
            ("income_tax", "government.balance", "0"),
            ("tax_subsidy", "agents.income", "0"),
        ),
    }
    (tmp_path / "expected-mechanism-matrix.json").write_text(
        json.dumps(sorted(expected), indent=2) + "\n", encoding="utf-8"
    )

    def generate(selected: CandidateMechanismRegistryRequest) -> artifacts.ArtifactRef:
        return asyncio.run(
            execute_candidate_mechanism_registry(case.store, selected, trust=case.trust)
        )

    def mechanisms(view: CandidateMechanismRegistryRead) -> set[tuple[tuple[str, str, str], ...]]:
        return {
            tuple(
                (action.operator, action.target_slot, str(action.target["value"]))
                for action in row.actions
            )
            for row in view.candidates
        }

    unmodeled = generate(request)
    offline = read_candidate_mechanism_registry(case.store, unmodeled, trust=case.trust)
    assert offline.provider.state == "disabled"
    assert offline.coverage == "selected_grammar_and_observed_proposals_only"
    assert mechanisms(offline) == expected
    assert offline.candidate_count == len(offline.candidates)
    assert offline.execution_key.startswith("sha256:")
    assert offline.candidate_set_digest.startswith("sha256:")
    first_page = read_candidate_mechanism_registry_page(
        case.store, unmodeled, trust=case.trust, offset=0, page_size=1
    )
    second_page = read_candidate_mechanism_registry_page(
        case.store, unmodeled, trust=case.trust, offset=1, page_size=1
    )
    assert first_page.registry_ref == second_page.registry_ref == unmodeled
    assert first_page.candidate_set_digest == second_page.candidate_set_digest
    assert first_page.candidate_count == second_page.candidate_count == len(offline.candidates)
    assert first_page.next_offset == 1 and second_page.next_offset == 2
    assert (
        first_page.candidates[0].mechanism_key,
        second_page.candidates[0].mechanism_key,
    ) == tuple(row.mechanism_key for row in offline.candidates[:2])
    with pytest.raises(ValueError, match="candidate_registry_page_offset_out_of_range"):
        read_candidate_mechanism_registry_page(
            case.store,
            unmodeled,
            trust=case.trust,
            offset=len(offline.candidates) + 1,
            page_size=1,
        )
    same_subsidy = tuple(row for row in offline.excluded if row.policy_id.startswith("rewrite_"))
    assert len(same_subsidy) == 10
    base_subsidy = next(
        row
        for row in offline.candidates
        if len(row.actions) == 1
        and row.actions[0].operator == "tax_subsidy"
        and row.actions[0].target_slot == "agents.income"
        and str(row.actions[0].target["value"]) == "0"
    )
    assert {(row.reason_code, row.equivalent_candidate_id) for row in same_subsidy} == {
        ("candidate_same_mechanism", base_subsidy.candidate_id)
    }
    forward = next(row for row in offline.candidates if "forward_order" in row.source_policy_ids)
    reordered = next(row for row in offline.excluded if row.policy_id == "same_order_rearranged")
    assert reordered.equivalent_candidate_id == forward.candidate_id

    controlled, profile = _persist_model_fixture(case, tmp_path)
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_API_KEY", "sk-local-l07-synthetic")
    monkeypatch.setenv("POLISYOS_LLM_GATEWAY_MAX_RETRIES", "0")
    monkeypatch.setenv("POLISYOS_LLM_CACHE_TTL_S", "0")
    monkeypatch.setenv("POLISYOS_LLM_PROMPT_SANITIZER", "false")
    with ControlledCandidateGateway() as gateway:
        for key, value in gateway.environment().items():
            monkeypatch.setenv(key, value)
        gateway.set_fixture(controlled, problem=case.problem, provider_profile=profile)
        gateway.admit_compiled_problem(case.problem)
        selected_model = request.model_copy(update={"model_id": profile.model_id})
        with_model = generate(selected_model)
    with_failure = generate(selected_model)
    fresh = _cli(case, tmp_path / "fresh-n6.json", ref=with_model)
    failed = read_candidate_mechanism_registry(case.store, with_failure, trust=case.trust)
    assert fresh.provider.state == "produced", fresh.provider.reason_code
    assert fresh.provider.successful_calls >= 3
    assert fresh.provider.source_ref is not None
    gateway_trace = tuple((tmp_path / "model-wire").glob("*/request.json.gz"))
    assert len(gateway_trace) >= 3
    captured = [json.loads(gzip.decompress(path.read_bytes())) for path in gateway_trace]
    assert any(
        str(request.baseline_ref.artifact_id) in json.dumps(call["messages"]) for call in captured
    )
    proposal = GenerationSourceRepository(case.store).load_candidate_proposal_for_served_job(
        fresh.provider.source_ref,
        job_id=request.job_id,
        run_id=request.run_id,
        tenant_id=request.tenant_id,
        cell_id=request.cell_id,
        raw_request=case.problem.nl_provenance.raw_request,
    )
    assert proposal.proposal.llm_calls
    projection = fresh.model_projection
    assert projection is not None
    assert projection.use == "exploratory_atoms_only"
    assert projection.relation_status == "not_established"
    assert projection.source_ref == fresh.provider.source_ref
    assert projection.policy_id == "controlled_proposals"
    assert projection.intervention_ids == ("causally_distinct", "fantasy_metric")
    assert offline.model_projection is None and failed.model_projection is None
    assert (
        page_candidate_mechanism_registry(fresh, offset=0, page_size=1).model_projection
        == projection
    )

    # A dependency must stay a single program, even when the same ungrouped
    # draft could be projected for exploratory search.
    source_policy = proposal.proposal.trinity_bundle.policy_spec
    first_action, second_action = source_policy.interventions
    ordered_policy = source_policy.model_copy(
        update={
            "interventions": [
                first_action,
                second_action.model_copy(
                    update={"execution_prerequisites": [first_action.intervention_id]}
                ),
            ]
        }
    )
    assert candidate_registry._model_programs(ordered_policy) == (ordered_policy,)
    original_path = case.store._paths(projection.source_ref.artifact_id)[0]
    held_path = tmp_path / "withheld-model-proposal.blob"
    original_path.rename(held_path)
    try:
        with pytest.raises(ValueError, match="n4_candidate_proposal_cas_integrity_failed"):
            read_candidate_mechanism_registry(case.store, with_model, trust=case.trust)
    finally:
        held_path.rename(original_path)
    restored = read_candidate_mechanism_registry(case.store, with_model, trust=case.trust)
    assert restored.model_projection == projection
    assert mechanisms(fresh) == expected | {(("income_tax", "agents.income", "0"),)}
    assert len(fresh.candidates) == len(expected) + 1
    assert [(row.origin, row.reason_code) for row in fresh.excluded if row.origin == "model"] == [
        ("model", "candidate_outcome_metric_unresolved")
    ]
    assert failed.provider.state == "limited" and failed.provider.source_ref is not None
    assert failed.provider.successful_calls == 0 and mechanisms(failed) == expected
    (tmp_path / "failed-provider-n6.json").write_text(failed.model_dump_json(), encoding="utf-8")
    (tmp_path / "offline-n6.json").write_text(offline.model_dump_json(), encoding="utf-8")
    (tmp_path / "case-request.json").write_text(request.model_dump_json(), encoding="utf-8")
    # Rewrite one semantic row while preserving the producer and exact source
    # edges. The fresh registry reader must derive the missing row again.
    manifest = case.store.get_manifest(with_model)
    forged_raw = fresh.model_dump(mode="json", exclude={"registry_ref", "model_projection"})
    forged_raw["candidates"].pop()
    forged = case.store.put_json(
        forged_raw,
        artifacts.PutOptions(
            kind=fresh.ARTIFACT_KIND,
            media_type=fresh.ARTIFACT_MEDIA_TYPE,
            schema=manifest.artifact_schema,
            producer=manifest.producer,
            inputs=manifest.inputs,
        ),
        canon_spec=canon.CanonSpec(forbid_floats=False),
        return_selected_profile=True,
    )
    with pytest.raises(ValueError, match="candidate_registry_denominator_binding_mismatch"):
        read_candidate_mechanism_registry(case.store, forged, trust=case.trust)
    if raw_baseline:
        old = TemporalPolicyBaselineRead.model_validate_json(
            (Path(raw_baseline) / "historical.json").read_bytes()
        )
        wrong_basis = fresh.model_dump(mode="json", exclude={"registry_ref", "model_projection"})
        wrong_basis["request"]["baseline_ref"] = old.comparison_ref.model_dump(mode="json")
        wrong_inputs = [
            artifacts.input_ref_from_artifact_ref(old.comparison_ref, role="temporal_baseline")
            if item.role == "temporal_baseline"
            else item
            for item in manifest.inputs
        ]
        borrowed = case.store.put_json(
            wrong_basis,
            artifacts.PutOptions(
                kind=fresh.ARTIFACT_KIND,
                media_type=fresh.ARTIFACT_MEDIA_TYPE,
                schema=manifest.artifact_schema,
                producer=manifest.producer,
                inputs=wrong_inputs,
            ),
            canon_spec=canon.CanonSpec(forbid_floats=False),
            return_selected_profile=True,
        )
        with pytest.raises(ValueError, match="candidate_registry_model_scope_mismatch"):
            read_candidate_mechanism_registry(case.store, borrowed, trust=case.trust)

    knob = ParameterSpec(
        param_id="funding_share",
        intervention_id="calibrated",
        param_path="params.rate",
        default_value="0.25",
        min_value="0.125",
        max_value="0.5",
    )
    calibrated = district_funding_action("calibrated")
    guarded = calibrated.model_copy(
        update={
            "target": SelectorAll(
                clauses=[
                    calibrated.target,
                    SelectorNot(clause=district_funding_action("other", target=1).target),
                ]
            )
        }
    )
    bounded_source = case.persist_grammar(
        district_funding_policy("bounded_funding", guarded).model_copy(
            update={"parameters": [knob]}
        )
    )
    bounded = _cli(
        case,
        tmp_path / "bounded-grammar-n6.json",
        request=request.model_copy(update={"grammar_refs": (bounded_source,)}),
    )
    assert bounded.provider.state == "disabled"
    assert bounded.baseline_scope == fresh.baseline_scope
    assert all(row.actions[0].target["kind"] == "all_of" for row in bounded.candidates)
    assert {
        (row.derivation, row.actions[0].direct_change["parameters"]["rate"])
        for row in bounded.candidates
    } == {
        ("authored", "0.25"),
        ("bounded_parameter", "0.125"),
        ("bounded_parameter", "0.5"),
    }
    assert {artifacts.artifact_ref_identity_key(row.source_ref) for row in bounded.candidates} == {
        artifacts.artifact_ref_identity_key(bounded_source)
    }


@pytest.mark.integration
def test_candidate_registry_enumerates_full_ordered_pair_denominator(tmp_path: Path) -> None:
    case = build_candidate_mechanism_case(
        tmp_path,
        operator_kinds=("tax_subsidy", "income_tax", "labor_market"),
    )
    grammar_refs = []
    for index, operator in enumerate(("tax_subsidy", "income_tax", "labor_market")):
        action = district_funding_action(f"atomic_{index}", operator=operator)
        parameter_name = "employment_threshold" if operator == "labor_market" else "rate"
        action = action.model_copy(
            update={
                "params": {
                    parameter_name: "0.1",
                    "target_world_slot": "agents.income",
                }
            }
        )
        parameter = ParameterSpec(
            param_id=f"coordinate_{index}",
            intervention_id=action.intervention_id,
            param_path=parameter_name,
            default_value="0.1",
            min_value="0.1",
            max_value="0.2",
        )
        grammar_refs.append(
            case.persist_grammar(
                district_funding_policy(f"operator_{index}", action).model_copy(
                    update={"parameters": [parameter]}
                )
            )
        )
    request = case.request.model_copy(
        update={"grammar_refs": tuple(grammar_refs), "composition_depth": 2}
    )
    ref = asyncio.run(execute_candidate_mechanism_registry(case.store, request, trust=case.trust))
    registry = read_candidate_mechanism_registry(case.store, ref, trust=case.trust)

    singles = tuple(candidate for candidate in registry.candidates if len(candidate.actions) == 1)
    pairs = tuple(candidate for candidate in registry.candidates if len(candidate.actions) == 2)
    assert len(singles) == 6
    assert len(pairs) == 36
    assert registry.candidate_count == 42
    assert registry.candidate_set_digest.startswith("sha256:")
    assert all(candidate.origin == "composition" for candidate in pairs)
    assert all(candidate.derivation == "composition" for candidate in pairs)
    assert all(candidate.actions[1].execution_prerequisites == (0,) for candidate in pairs)
    assert all(candidate.source_refs for candidate in registry.candidates)
    # Read all five pages through the CAS reader, including the short terminal page.
    pages = tuple(
        read_candidate_mechanism_registry_page(
            case.store, ref, trust=case.trust, offset=offset, page_size=10
        )
        for offset in range(0, registry.candidate_count, 10)
    )
    assert len(pages) == 5
    first_page, next_page = pages[:2]
    assert first_page.registry_ref == next_page.registry_ref == ref
    assert first_page.candidate_set_digest == next_page.candidate_set_digest
    assert first_page.candidate_count == next_page.candidate_count == 42
    assert first_page.next_offset == next_page.offset == 10
    assert pages[-1].offset == 40 and len(pages[-1].candidates) == 2
    assert pages[-1].next_offset is None
    paged = _collect_verified_registry_pages(registry, pages)
    assert paged == registry.candidates
    with pytest.raises(ValueError, match="candidate_registry_page_chain_incomplete"):
        _collect_verified_registry_pages(registry, pages[:-1])
    with pytest.raises(ValueError, match="candidate_registry_page_offset_mismatch"):
        _collect_verified_registry_pages(registry, (pages[0], *pages[2:]))
    with pytest.raises(ValueError, match="candidate_registry_page_scope_mismatch"):
        _collect_verified_registry_pages(
            registry,
            (
                pages[0],
                pages[1].model_copy(update={"candidate_set_digest": "sha256:" + "f" * 64}),
                *pages[2:],
            ),
        )
    substituted = pages[1].model_copy(
        update={"candidates": (registry.candidates[0], *pages[1].candidates[1:])}
    )
    with pytest.raises(ValueError, match="candidate_registry_page_content_mismatch"):
        _collect_verified_registry_pages(registry, (pages[0], substituted, *pages[2:]))
    removed_candidate = pages[1].model_copy(
        update={
            "candidates": (pages[1].candidates[0], *pages[1].candidates[2:]),
            "next_offset": pages[1].offset + len(pages[1].candidates) - 1,
        }
    )
    with pytest.raises(ValueError, match="candidate_registry_page_content_mismatch"):
        _collect_verified_registry_pages(registry, (pages[0], removed_candidate, *pages[2:]))
    with pytest.raises(ValueError, match="candidate_registry_page_after_terminal"):
        _collect_verified_registry_pages(registry, (*pages, None))

    triple_ref = asyncio.run(
        execute_candidate_mechanism_registry(
            case.store, request.model_copy(update={"composition_depth": 3}), trust=case.trust
        )
    )
    triple_registry = read_candidate_mechanism_registry(case.store, triple_ref, trust=case.trust)
    triples = tuple(row for row in triple_registry.candidates if len(row.actions) == 3)
    assert triples
    assert all(
        row.actions[index].execution_prerequisites == (index - 1,)
        for row in triples
        for index in range(1, 3)
    )
    triple_pages = tuple(
        page_candidate_mechanism_registry(triple_registry, offset=offset, page_size=31)
        for offset in range(0, triple_registry.candidate_count, 31)
    )
    assert (
        _collect_verified_registry_pages(triple_registry, triple_pages)
        == triple_registry.candidates
    )

    shuffled = request.model_copy(update={"grammar_refs": tuple(reversed(grammar_refs))})
    shuffled_ref = asyncio.run(
        execute_candidate_mechanism_registry(case.store, shuffled, trust=case.trust)
    )
    shuffled_registry = read_candidate_mechanism_registry(
        case.store, shuffled_ref, trust=case.trust
    )
    assert {row.mechanism_key for row in shuffled_registry.candidates} == {
        row.mechanism_key for row in registry.candidates
    }
    assert shuffled_registry.execution_key == registry.execution_key
    assert shuffled_registry.candidate_set_digest == registry.candidate_set_digest


@pytest.mark.integration
def test_candidate_composition_limit_rejects_before_product(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = build_candidate_mechanism_case(tmp_path, operator_kinds=("income_tax",))
    grammar_refs = tuple(
        case.persist_grammar(
            district_funding_policy(
                f"limited_rate_{index}",
                district_funding_action(
                    f"limited_rate_action_{index}",
                    operator="income_tax",
                    rate=f"0.{index + 1:02d}",
                ),
            )
        )
        for index in range(28)
    )
    request = case.request.model_copy(update={"grammar_refs": grammar_refs, "composition_depth": 3})

    def forbidden_product(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("composition product ran before its materialization cap")

    monkeypatch.setattr(candidate_registry, "product", forbidden_product)
    with pytest.raises(
        ValueError, match="candidate_registry_composition_space_exceeds_materialization_limit"
    ):
        asyncio.run(execute_candidate_mechanism_registry(case.store, request, trust=case.trust))


@pytest.mark.integration
def test_native_registry_reads_a_different_channel_and_registered_operator(tmp_path: Path) -> None:
    case = build_candidate_mechanism_case(
        tmp_path,
        channel="online",
        operator_kinds=("tax_subsidy", "labor_market"),
    )
    baseline = read_temporal_policy_baseline(
        case.store, case.request.baseline_ref, trust=case.trust
    )
    point = baseline.conditional_current_estimate
    assert (point.registered, point.possible_completed) == (128, (104, 104))
    employment = district_funding_action("open_pathway", operator="labor_market").model_copy(
        update={"params": {"employment_threshold": "0.4"}}
    )
    new_program = case.persist_grammar(district_funding_policy("employment_pathway", employment))
    view = _cli(
        case,
        tmp_path / "online-grammar-n6.json",
        request=case.request.model_copy(
            update={"grammar_refs": (*case.request.grammar_refs, new_program)}
        ),
    )
    assert view.baseline_scope.channel == "online"
    assert view.provider.state == "disabled"
    assert not view.excluded
    observed_pairs = [
        (row.actions[0].operator, row.actions[0].target_slot) for row in view.candidates
    ]
    assert len(observed_pairs) == 2
    assert len(set(observed_pairs)) == 2
    assert set(observed_pairs) == {
        ("tax_subsidy", "agents.income"),
        ("labor_market", "agents.income"),
    }
    mechanism_keys = [row.mechanism_key for row in view.candidates]
    assert mechanism_keys == sorted(mechanism_keys)
    labor_candidate = next(
        row for row in view.candidates if row.actions[0].operator == "labor_market"
    )
    assert "agents.is_employed" in labor_candidate.actions[0].writes_slots
