from __future__ import annotations

import ast
import copy
import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from polisyos.ir.governance.policy_spec import InterventionSpec, PolicySpec
from polisyos.ir.governance.problem_frame import ProblemDomain, ProblemFrame
from polisyos.ir.governance.schedule import ScheduleSpec
from polisyos.ir.governance.selector_expr import SelectorPredicate
from polisyos.ir.model_layer.model_spec import ModelSpec
from polisyos.ir.model_layer.types import SelectorOperator
from polisyos.ir.trinity import TrinityBundle
from polisyos.runtime.quality import design_generation as dg
from polisyos.runtime.quality.credal_reference import CredalReference
from polisyos.runtime.quality.cycle_substrate import (
    CycleSubstrateContext,
    build_cycle_substrate_context,
)
from polisyos.runtime.quality.design_generation import (
    SUPPORTED_GENERATION_MODEL_IDS,
    DesignGenerationError,
    SurrogateRanking,
    firewall_issues_for_result,
    generate_design_candidates_under_a,
    validate_design_generation_strangle_receipts,
)
from polisyos.runtime.quality.design_problem import DesignProblem
from polisyos.runtime.quality.generation_cycle import _build_boundary_world_model_record
from polisyos.runtime.quality.intervention_substrate import (
    load_l6_intervention_substrate,
    production_composed_world_model_record,
)
from polisyos.runtime.quality.substrate_registry import (
    SubstrateRegistry,
    build_substrate_registry_from_existing_catalogs,
)
from polisyos.scientist.agent import formalizer as formalizer_owner
from polisyos.scientist.agent.drafter_clients import LLMDrafterAgent, MockDrafterAgent
from polisyos.scientist.agent.formalizer import (
    FormalizerSchemaValidationError,
    LLMFormalizerAgent,
    trinity_bundle_formalizer_generator_path,
)
from polisyos.scientist.agent.prompts import get_formalizer_prompt
from polisyos.scientist.agent.protocols import DraftResult
from polisyos.scientist.orchestration.llm.gateway_client import (
    GatewayLLMResponse,
    GatewayUsage,
)
from tools.quality.validation import capture_layer3_gy_design_generation_replay as capture
from tools.quality.validation import check_layer3_gy_design_generation_contract as contract
from tools.quality.validation import check_layer3_gy_second_domain_pack as second_domain_pack

REPO_ROOT = Path(__file__).resolve().parents[4]
DESIGN_GENERATION_PATH = REPO_ROOT / "src/polisyos/runtime/quality/design_generation.py"
_WORLD_MODEL_RECORD_REF = "world_model_record_a258fda4b7ceffd0"


def _recordings() -> list[dict[str, Any]]:
    return contract._load_recordings(REPO_ROOT)


def _test_design_problem() -> dg.DesignProblem:
    return contract._design_problem(
        {
            "design_problem_id": "gy_n4_test_problem",
            "domain": "ua_msme_cgf_decisive_capture",
        }
    )


@lru_cache(maxsize=1)
def _unit_credal_reference() -> CredalReference:
    """Use a unit-* reference only for local CG mechanics, never production K_ref."""

    from tests.unit.runtime.quality.test_grounding_relation import _reference

    return _reference()


def _unit_credal_reference_for_candidate_generation(
    _repo_root: Path, *, world_model_record: object | None = None
) -> CredalReference:
    """Use the unit fixture only when N4 has no selected WMR context."""

    if world_model_record is not None:
        raise AssertionError("unit-* reference cannot stand in for a selected WMR binding")
    return _unit_credal_reference()


@pytest.fixture(scope="module")
def selected_substrate_source_context(
    tmp_path_factory: pytest.TempPathFactory,
) -> Any:
    """Bind the live education-source tests to the linked physical owner."""

    from tests._helpers.selected_substrate_source_context import (
        select_substrate_source_context,
    )

    workspace_root = tmp_path_factory.mktemp("education-substrate-wmr")
    return select_substrate_source_context(REPO_ROOT, workspace_root=workspace_root)


def test_education_catalog_paths_follow_a_distinct_linked_owner(tmp_path: Path) -> None:
    """Exercise the external-owner layout even when this checkout owns the data."""
    from tests._helpers.selected_substrate_source_context import select_substrate_source_context

    checkout = tmp_path / "code"
    workspace = tmp_path / "output"
    checkout.mkdir()
    workspace.mkdir()
    source = (REPO_ROOT / "production_data").resolve(strict=True)
    (checkout / "production_data").symlink_to(source, target_is_directory=True)
    context = select_substrate_source_context(checkout, workspace_root=workspace)
    paths = second_domain_pack._owner_paths(checkout, source_context=context)
    for path in (paths["l1_dcat"], paths["l2_skg"]):
        assert path.is_relative_to(source)
        assert not path.is_relative_to(checkout)
        assert path.resolve(strict=True).is_relative_to(source)


@lru_cache(maxsize=1)
def _historical_education_prompt_context() -> tuple[DesignProblem, object]:
    """Replay frozen candidate vocabulary without presenting it as current L6."""

    frozen = second_domain_pack._load_frozen_bundle(REPO_ROOT)
    problem = DesignProblem.model_validate(frozen["smoke_problem"]["design_problem"])
    context = second_domain_pack._build_historical_replay_cycle_substrate_context(
        REPO_ROOT,
        bundle=frozen,
        design_problem=problem,
    )
    assert context.intervention_substrate is None
    assert context.authority_purpose == "cycle_input_candidate_only"
    return problem, context


@lru_cache(maxsize=1)
def _current_education_cycle_context(
    source_context: Any,
) -> tuple[DesignProblem, object]:
    """Build candidate-only context from current L1/L2/S0/L6 owners."""

    from unittest.mock import patch

    original_connect = second_domain_pack.duckdb.connect

    def single_thread_connect(*args: Any, **kwargs: Any) -> Any:
        connection = original_connect(*args, **kwargs)
        connection.execute("SET threads=1")
        return connection

    with patch.object(second_domain_pack.duckdb, "connect", single_thread_connect):
        paths = second_domain_pack._owner_paths(
            REPO_ROOT,
            source_context=source_context,
        )
        data_root = (REPO_ROOT / "production_data").resolve(strict=True)
        assert source_context.source_owner_root == data_root.parent
        assert not source_context.workspace_root.is_relative_to(source_context.source_owner_root)
        for path in (paths["l1_dcat"], paths["l2_skg"]):
            assert path.is_relative_to(data_root)
            assert path.resolve(strict=True).is_relative_to(data_root)
            if source_context.source_owner_root != REPO_ROOT:
                assert not path.is_relative_to(REPO_ROOT)
        timings: dict[str, float] = {}
        census = second_domain_pack._build_census(
            REPO_ROOT,
            paths,
            timings,
            source_context=source_context,
        )
        facts = second_domain_pack._build_selected_domain_facts(
            REPO_ROOT,
            paths,
            census,
            timings,
            source_context=source_context,
        )
        problem = DesignProblem.model_validate(
            second_domain_pack._build_smoke_problem(census, facts)["design_problem"]
        )
        substrate_input = second_domain_pack._build_cycle_substrate_input_projection(census, facts)
        context = second_domain_pack._build_live_cycle_substrate_context(
            REPO_ROOT,
            census=census,
            substrate_input=substrate_input,
            design_problem=problem,
            source_context=source_context,
        )

    assert context.domain == facts["chosen_candidate"]
    assert context.substrate_registry_content_hash == facts["s0_registry"]["content_hash"]
    assert context.intervention_substrate is not None
    assert context.authority_purpose == "cycle_input_candidate_only"
    assert context.world_model_record.authority_status == "limited"
    assert all(row.status == "candidate_unbound" for row in context.candidate_levers)
    return problem, context


def test_prompt_slice_uses_pack_candidate_levers_without_binding_them() -> None:
    """N4 must prompt over all pack levers while preserving zero writability."""

    problem, context = _historical_education_prompt_context()
    assert context.intervention_substrate is None
    assert all(row.status == "candidate_unbound" for row in context.candidate_levers)

    frozen = second_domain_pack._load_frozen_bundle(REPO_ROOT)
    pack = frozen["pack"]
    registry = SubstrateRegistry.model_validate(
        pack["owner_query_results"]["s0_registry"]["registry_payload"]
    )
    selected_hashes = tuple(pack["components"]["substrate_registry"]["selected_entry_hashes"])
    world = _build_boundary_world_model_record(
        repo_root=REPO_ROOT,
        problem=problem,
        outcome=problem.outcome_of_interest.target_variable,
        policy_slot_ids=(problem.outcome_of_interest.target_variable,),
        substrate_registry=registry,
        selected_registry_entry_hashes=selected_hashes,
    )
    with pytest.raises(
        ValueError,
        match="cycle_substrate_pack_invalid:cycle_substrate_registry_owner_rederive_mismatch",
    ):
        second_domain_pack.project_second_domain_cycle_substrate_context(
            frozen,
            repo_root=REPO_ROOT,
            design_problem=problem,
            world_model_record=world,
            intervention_substrate=load_l6_intervention_substrate(REPO_ROOT),
        )

    result = dg.derive_lever_space_prompt_slice(
        problem,
        repo_root=REPO_ROOT,
        cycle_substrate_context=context,
    )

    assert result.status == "derived"
    assert {row.operator_kind for row in result.entries} == {
        "education_blended_learning",
        "education_stem_education",
        "education_teaching_method",
        "education_dialogic_reading_modality",
    }
    assert {row.instrument for row in result.entries} == {
        "education.blended_learning",
        "education.stem_education",
        "education.teaching_method",
        "education.dialogic_reading_modality",
    }
    assert {row.binding_status for row in result.entries} == {"candidate_unbound"}
    assert all(not row.target_world_slots for row in result.entries)
    assert all(row.candidate_entry_content_hash for row in result.entries)
    assert all(row.context_binding_hash == context.context_binding_hash for row in result.entries)
    assert all(
        row.world_model_record_content_hash == context.world_model_record_content_hash
        for row in result.entries
    )


def test_prompt_slice_rejects_context_for_another_design_problem() -> None:
    """A content-valid context is not a reusable hint for a changed problem."""

    problem, context = _historical_education_prompt_context()
    changed = problem.model_copy(
        update={"problem_statement": problem.problem_statement + " Changed."}
    )

    with pytest.raises(dg.DesignGenerationError) as error:
        dg.derive_lever_space_prompt_slice(
            changed,
            repo_root=REPO_ROOT,
            cycle_substrate_context=context,
        )

    assert error.value.code == "cycle_substrate_design_problem_mismatch"


def test_prompt_slice_uses_context_bound_l6_vocabulary_not_model_filter() -> None:
    """A free-text candidate cannot suppress the active world's owner knobs."""

    payload = _test_design_problem().model_dump(mode="python")
    payload["domain"] = "Ukraine economic policy"
    payload["candidate_lever_space"] = {
        "allowed_operator_kinds": ["credit_guarantee"],
        "candidate_levers": [
            {
                "lever_id": "state_backed_credit_guarantee",
                "operator_kind": "credit_guarantee",
                "instrument": "state-backed credit guarantee",
                "target_slot": "msme_credit_access",
            }
        ],
    }
    problem = DesignProblem.model_validate(payload)
    registry = build_substrate_registry_from_existing_catalogs(REPO_ROOT)
    world = production_composed_world_model_record(REPO_ROOT)
    bundle = load_l6_intervention_substrate(REPO_ROOT)
    selected_hashes = tuple(
        entry.entry_content_hash for entry in world.substrate_registry_ref.resolved_entries
    )
    problem_ref = dg.gy_content_hash(problem.model_dump(mode="json"))
    substrate_input_hash = dg.gy_content_hash(
        {
            "design_problem_ref": problem_ref,
            "registry": registry.content_hash,
            "world": world.content_hash,
            "bundle": bundle.content_hash,
        }
    )
    context = build_cycle_substrate_context(
        design_problem_ref=problem_ref,
        domain=problem.domain,
        substrate_registry=registry,
        selected_registry_entry_hashes=selected_hashes,
        world_model_record=world,
        intervention_substrate=bundle,
        candidate_levers=(),
        transport_context=None,
        source_pack_content_hash=None,
        substrate_input_content_hash=substrate_input_hash,
    )

    result = dg.derive_lever_space_prompt_slice(
        problem,
        repo_root=REPO_ROOT,
        cycle_substrate_context=context,
    )

    assert result.status == "derived"
    assert {entry.operator_kind for entry in result.entries} == {
        "budget_allocation_multiplier",
        "procurement_shock_intensity",
        "tax_relief_rate",
    }
    assert {entry.binding_status for entry in result.entries} == {"world_bound"}
    assert all(entry.target_world_slots for entry in result.entries)
    assert all(
        entry.context_binding_hash == context.context_binding_hash for entry in result.entries
    )
    assert all(
        entry.world_model_record_content_hash == world.content_hash for entry in result.entries
    )


def _selector() -> SelectorPredicate:
    return SelectorPredicate(
        field="id",
        operator=SelectorOperator.EQUALS,
        value="all",
    )


def _bundle(interventions: list[InterventionSpec]) -> TrinityBundle:
    return TrinityBundle(
        problem_frame=ProblemFrame(problem_id="problem_gy_n4_cgf", domain=ProblemDomain.FISCAL),
        policy_spec=PolicySpec(
            policy_id="policy_gy_n4_cgf",
            problem_frame_ref="sha256:" + "a" * 64,
            interventions=interventions,
        ),
        model_spec=ModelSpec(model_id="model_gy_n4_cgf", data_snapshot_ref="sha256:" + "b" * 64),
    )


def _valid_prompt_size_estimate() -> dict[str, int]:
    return {
        "frame_without_slice_chars": 1000,
        "frame_with_slice_chars": 1200,
        "slice_added_chars": 200,
        "frame_without_slice_estimated_tokens": 250,
        "frame_with_slice_estimated_tokens": 300,
        "slice_added_estimated_tokens": 50,
    }


def _lane0_prompt_slice() -> dg.LeverSpacePromptSlice:
    return dg.LeverSpacePromptSlice(
        status="derived",
        content_hash="sha256:" + "a" * 64,
        entries=(
            dg.LeverSpaceSliceEntry(
                operator_kind="lane0_test_lever",
                aliases=("lane0 test lever",),
                target_world_slots=("lane0_target_slot",),
                source_refs=("lane0.prompt_size.actual_frame_probe",),
            ),
        ),
        owner_refs=("lane0.prompt_size.actual_frame_probe",),
    )


def _alternate_honest_frozen_receipt_payload() -> dict[str, Any]:
    chain = {
        "cg1_certificate_id": "cg1_cert_" + "1" * 16,
        "cg1_content_hash": "sha256:" + "1" * 64,
        "cg2_certificate_id": "cg2_cert_" + "2" * 16,
        "cg2_content_hash": "sha256:" + "2" * 64,
        "cg3_certificate_id": "cg3_cert_" + "3" * 16,
        "cg3_content_hash": "sha256:" + "3" * 64,
    }
    dispositions = [
        {
            "proposal_id": "proposal_shadow",
            "candidate_id": "candidate_shadow",
            "disposition": "shadow_bound",
            "selected_relation": "exact",
            "identified_atom_id": "atom_shadow",
            "legacy_exact_match": "would_reject",
            "certificate_chain": copy.deepcopy(chain),
        },
        {
            "proposal_id": "proposal_existing",
            "candidate_id": "candidate_existing",
            "disposition": "shadow_bound",
            "selected_relation": "exact",
            "identified_atom_id": "atom_existing",
            "legacy_exact_match": "would_bind",
            "certificate_chain": copy.deepcopy(chain),
        },
        {
            "proposal_id": "proposal_unknown_b",
            "candidate_id": None,
            "disposition": "unknown_blocked",
            "selected_relation": "unknown",
            "identified_atom_id": None,
            "legacy_exact_match": "would_reject",
            "certificate_chain": copy.deepcopy(chain),
        },
    ]
    payload: dict[str, Any] = {
        "schema_version": contract.DESIGN_GENERATION_CONTRACT_SCHEMA_VERSION,
        "behavioral_mutations": [],
        "recording_fixture_hash": "sha256:" + "4" * 64,
        "diagnostic_projection": dict(contract._FROZEN_DIAGNOSTIC_PROJECTION),
        "generation_results": [
            {
                "status": "generated",
                "effective_runtime_config": {},
                "diversity_report": {"candidate_count": 3},
                "grounding_disposition_summary": {
                    "total_candidates": 3,
                    "shadow_bound": 2,
                    "novel_cg3": 0,
                    "veto_false_analog": 0,
                    "abstain_or_blocked": 1,
                    "legacy_exact_match_would_bind": 1,
                    "legacy_exact_match_would_reject": 2,
                },
                "candidates": [
                    {
                        "candidate_id": "candidate_shadow",
                        "diversity_key": ["tax_relief", "all", "income", "rate"],
                    },
                    {
                        "candidate_id": "candidate_existing",
                        "diversity_key": ["income_tax", "all", "income", "rate"],
                    },
                ],
                "grounding_dispositions": dispositions,
            }
        ],
        "recording_set_coverage": {
            "recording_count": 1,
            "all_recordings_generated": True,
            "candidate_count": 3,
            "grounding_disposition_count": 3,
            "unique_diversity_key_count": 3,
            "has_legacy_rejected_shadow_binding": True,
            "has_novel_cg3_route": False,
            "coverage_status": "covered",
            "grounding_summary": {
                "total_candidates": 3,
                "shadow_bound": 2,
                "novel_cg3": 0,
                "veto_false_analog": 0,
                "abstain_or_blocked": 1,
                "legacy_exact_match_would_bind": 1,
                "legacy_exact_match_would_reject": 2,
            },
        },
        "grounding_payoff": {
            "recording_count": 1,
            "recorded_candidate_count": 3,
            "before_legacy_exact_match": {"would_bind": 1, "would_reject": 2},
            "after_cgf": {
                "shadow_bound": 2,
                "novel_cg3": 0,
                "veto_false_analog": 0,
                "abstain_or_blocked": 1,
            },
            "payoff_shadow_bindings_legacy_rejected": [
                {
                    "proposal_id": "proposal_shadow",
                    "candidate_id": "candidate_shadow",
                    "selected_relation": "exact",
                    "identified_atom_id": "atom_shadow",
                    "cg1_certificate_id": chain["cg1_certificate_id"],
                    "cg1_content_hash": chain["cg1_content_hash"],
                    "legacy_exact_match": "would_reject",
                }
            ],
            "novel_routes": [],
            "recorded_vetoes": [],
            "synthetic_cg3_handoff": {},
        },
        "positive_gate": {
            "candidate_count": 3,
            "grounding_disposition_count": 3,
            "grounding_summary": {
                "total_candidates": 3,
                "shadow_bound": 2,
                "novel_cg3": 0,
                "veto_false_analog": 0,
                "abstain_or_blocked": 1,
                "legacy_exact_match_would_bind": 1,
                "legacy_exact_match_would_reject": 2,
            },
            "unique_diversity_key_count": 3,
        },
        "recording_set_gate": {},
        "problem_variation_probe": {},
        "synthetic_cg3_handoff_probe": {},
    }
    live_for_gate = copy.deepcopy(payload["generation_results"])
    live_for_gate[0]["effective_runtime_config"]["prompt_size_estimate"] = (
        _valid_prompt_size_estimate()
    )
    payload["prompt_size_gate"] = contract._prompt_size_gate(live_for_gate)
    payload["frozen_payoff_receipt"] = contract._build_frozen_payoff_receipt(payload)
    return payload


def _live_payload_for_frozen(payload: dict[str, Any]) -> dict[str, Any]:
    live = copy.deepcopy(payload)
    live.pop("frozen_payoff_receipt", None)
    for result in live["generation_results"]:
        result.setdefault("effective_runtime_config", {})["prompt_size_estimate"] = (
            _valid_prompt_size_estimate()
        )
    live["prompt_size_gate"] = contract._prompt_size_gate(live["generation_results"])
    return live


def _intervention(intervention_id: str) -> InterventionSpec:
    return InterventionSpec(
        intervention_id=intervention_id,
        kind="tax_relief_rate",
        target=_selector(),
        schedule=ScheduleSpec(start_step=0, duration_steps=1),
        params={"rate": Decimal("0.08")},
    )


def _formalizer_call(*, parsed_json: object) -> dg.LLMGenerationCall:
    return dg.LLMGenerationCall(
        call_index=0,
        role_hint="formalizer",
        status="success",
        model_id=SUPPORTED_GENERATION_MODEL_IDS[1],
        prompt_hash="sha256:" + "c" * 64,
        raw_llm_response=json.dumps(parsed_json, sort_keys=True, default=str),
        parsed_json=parsed_json,
    )


def _imports_name_from(module: ast.Module, owner: str, symbol: str) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == owner
        and any(alias.name == symbol for alias in node.names)
        for node in module.body
    )


def _assigns_module_name(module: ast.Module, symbol: str) -> bool:
    for node in module.body:
        targets: tuple[ast.expr, ...]
        if isinstance(node, ast.Assign):
            targets = tuple(node.targets)
        elif isinstance(node, ast.AnnAssign):
            targets = (node.target,)
        else:
            continue
        if any(isinstance(target, ast.Name) and target.id == symbol for target in targets):
            return True
    return False


def _llm_call() -> dg.LLMGenerationCall:
    return dg.LLMGenerationCall(
        call_index=0,
        model_id=SUPPORTED_GENERATION_MODEL_IDS[1],
        prompt_hash="sha256:" + "c" * 64,
        raw_llm_response="{}",
    )


def _recording_with_successful_first_response() -> dict[str, Any]:
    recording = next(
        item
        for item in _recordings()
        if isinstance(item.get("responses"), list)
        and item["responses"]
        and item["responses"][0].get("status") != "error"
    )
    return copy.deepcopy(recording)


class GatewayUnavailableClient:
    async def list_model_ids(self, *, timeout: float | None = None) -> list[str]:
        raise RuntimeError("gateway down")


class ClosableCatalogClient:
    def __init__(self, *, model_ids: list[str]) -> None:
        self._model_ids = list(model_ids)
        self.closed = False

    async def list_model_ids(self, *, timeout: float | None = None) -> list[str]:
        return list(self._model_ids)

    async def aclose(self) -> None:
        self.closed = True


class RecordedClientWithCatalog(contract.RecordedGenerationReplayClient):
    def __init__(
        self,
        recording: dict[str, Any],
        *,
        model_ids: list[str],
        replay_client: Any | None = None,
    ) -> None:
        super().__init__(recording)
        self._model_ids = list(model_ids)
        self._replay_client = replay_client

    async def list_model_ids(self, *, timeout: float | None = None) -> list[str]:
        return list(self._model_ids)

    async def generate(self, **kwargs: Any) -> GatewayLLMResponse:
        if self._replay_client is not None:
            return await self._replay_client.generate(**kwargs)
        return await super().generate(**kwargs)


class OfflineTextReplayWithCatalog(RecordedClientWithCatalog):
    """Serve checked text at the local fixture's free rate, without historical usage."""

    async def generate(self, **kwargs: Any) -> GatewayLLMResponse:
        """Price only this offline delivery. Historic tokens and spend remain unknown."""
        original = await super().generate(**kwargs)
        return GatewayLLMResponse(
            content=original.content,
            model=original.model,
            provider="offline_text_fixture",
            usage=GatewayUsage(cost_usd=0.0, cost_status="known", usage_status="missing"),
            raw={"content": original.content, "usage": {"cost_usd": 0.0}},
        )


class BadOrganReplayClient(contract.RecordedGenerationReplayClient):
    def __init__(
        self,
        recording: dict[str, Any],
        *,
        bad_role: str,
        replay_client: Any | None = None,
    ) -> None:
        super().__init__(recording)
        self._bad_role = bad_role
        self._replay_client = replay_client

    async def generate(self, **kwargs: Any) -> GatewayLLMResponse:
        user = str(kwargs.get("user") or "")
        role = ""
        if "Generate a draft JSON object" in user:
            role = "draft"
        elif "Generate a valid TrinityBundle" in user:
            role = "formalizer"
        elif "Provide your critique as a JSON object" in user:
            role = "critic"
        if role == self._bad_role:
            return GatewayLLMResponse(
                content="{bad json",
                usage=GatewayUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
                model=SUPPORTED_GENERATION_MODEL_IDS[0],
                provider="recorded_gateway_replay",
            )
        if self._replay_client is not None:
            return await self._replay_client.generate(**kwargs)
        return await super().generate(**kwargs)


class StaticLLMClient:
    def __init__(self, content: str) -> None:
        self.content = content

    async def generate(self, **kwargs: Any) -> GatewayLLMResponse:
        return GatewayLLMResponse(
            content=self.content,
            usage=GatewayUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            model=SUPPORTED_GENERATION_MODEL_IDS[1],
            provider="unit_static",
        )


class CaptureDrafterPromptClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def generate(self, **kwargs: Any) -> GatewayLLMResponse:
        self.calls.append(dict(kwargs))
        return GatewayLLMResponse(
            content=json.dumps(
                {
                    "draft_id": "draft_prompt_lane0",
                    "problem_frame_ref": "gy_n4_test_problem",
                    "narrative": "Use a candidate lever from the grounding slice.",
                    "interventions": [],
                    "rationale": "Lane-0 prompt assembly witness.",
                    "alternatives_considered": [],
                    "confidence": 0.5,
                }
            ),
            usage=GatewayUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            model=SUPPORTED_GENERATION_MODEL_IDS[1],
            provider="unit_capture",
        )


class TerminalCriticTransientClient:
    def __init__(self, *, persistent_failure: bool = False) -> None:
        self.persistent_failure = persistent_failure
        self.critic_attempts = 0
        self.critic_prompt_hashes: list[str] = []

    async def list_model_ids(self, *, timeout: float | None = None) -> list[str]:
        return [SUPPORTED_GENERATION_MODEL_IDS[1]]

    async def generate(self, **kwargs: Any) -> GatewayLLMResponse:
        user = str(kwargs.get("user") or "")
        if "Generate a draft JSON object" in user:
            payload = {
                "draft_id": "draft_terminal_salvage",
                "problem_frame_ref": "gy_n4_test_problem",
                "narrative": "Payroll tax relief for affected MSMEs.",
                "interventions": [
                    {
                        "intervention_id": "tax_credit_alias_probe",
                        "kind": "tax_credit_rate",
                        "target": _selector().model_dump(mode="json"),
                        "schedule": {"start_step": 0, "duration_steps": 1},
                        "params": {
                            "rate": "0.08",
                            "target_world_slot": "global.tax_rate",
                            "sign": "decrease",
                            "outcome_slots": ["government.balance"],
                            "effect_path": [
                                "tax_relief_rate",
                                "global.tax_rate",
                                "government.balance",
                            ],
                            "estimand": "average_treatment_effect",
                        },
                    }
                ],
                "rationale": "Uses registered tax-relief mechanism vocabulary.",
                "confidence": 0.82,
            }
            return self._response(payload, role="draft")
        if "Review the draft and return strict JSON with findings" in user:
            return self._response({"findings": [], "confidence_adjustment": 0.0}, role="pass")
        if "Integrate findings and return strict JSON" in user:
            return self._response(
                {
                    "narrative": "Payroll tax relief for affected MSMEs.",
                    "interventions": [
                        {
                            "intervention_id": "tax_credit_alias_probe",
                            "kind": "tax_credit_rate",
                            "target": _selector().model_dump(mode="json"),
                            "schedule": {"start_step": 0, "duration_steps": 1},
                            "params": {
                                "rate": "0.08",
                                "target_world_slot": "global.tax_rate",
                                "sign": "decrease",
                                "outcome_slots": ["government.balance"],
                                "effect_path": [
                                    "tax_relief_rate",
                                    "global.tax_rate",
                                    "government.balance",
                                ],
                                "estimand": "average_treatment_effect",
                            },
                        }
                    ],
                    "rationale": "No revisions required.",
                    "confidence": 0.82,
                },
                role="consolidation",
            )
        if "Generate a valid TrinityBundle" in user:
            intervention = InterventionSpec(
                intervention_id="tax_credit_alias_probe",
                kind="tax_credit_rate",
                target=_selector(),
                schedule=ScheduleSpec(start_step=0, duration_steps=1),
                params={
                    "rate": Decimal("0.08"),
                    "target_world_slot": "global.tax_rate",
                    "sign": "decrease",
                    "outcome_slots": ["government.balance"],
                    "effect_path": [
                        "tax_relief_rate",
                        "global.tax_rate",
                        "government.balance",
                    ],
                    "estimand": "average_treatment_effect",
                },
            )
            return self._response(
                _bundle([intervention]).model_dump(mode="json"), role="formalizer"
            )
        if "Provide your critique as a JSON object" in user:
            self.critic_attempts += 1
            problem_frame_text = user.split("PROBLEM FRAME:\n", 1)[1].split(
                "\n\nTRINITY BUNDLE TO REVIEW (copy ir_ref exactly: ", 1
            )[0]
            problem_frame_ref = json.loads(problem_frame_text)["frame_id"]
            ir_ref = user.split("TRINITY BUNDLE TO REVIEW (copy ir_ref exactly: ", 1)[1].split(
                "):", 1
            )[0]
            if not isinstance(problem_frame_ref, str) or not isinstance(ir_ref, str):
                raise AssertionError("critic request omitted its actual subject references")
            self.critic_prompt_hashes.append(
                dg.gy_content_hash(
                    {
                        "system": kwargs.get("system"),
                        "user": kwargs.get("user"),
                        "messages": kwargs.get("messages"),
                        "response_format": kwargs.get("response_format"),
                        "tools": kwargs.get("tools"),
                        "tool_choice": kwargs.get("tool_choice"),
                        "temperature": kwargs.get("temperature"),
                        "max_tokens": kwargs.get("max_tokens"),
                        "metadata": kwargs.get("metadata"),
                    }
                )
            )
            if self.persistent_failure or self.critic_attempts == 1:
                raise RuntimeError("Gateway request failed (429): rate_limit_exceeded")
            return self._response(
                {
                    "report_id": "critique_terminal_salvage",
                    "ir_ref": ir_ref,
                    "problem_frame_ref": problem_frame_ref,
                    "verdict": "APPROVE",
                    "issues": [],
                    "alignment_score": 0.93,
                    "completeness_score": 0.91,
                    "overall_quality": 0.92,
                    "reflexion_hint": "",
                },
                role="critic",
            )
        raise AssertionError(f"unexpected prompt: {user[:120]}")

    def _response(self, payload: dict[str, Any], *, role: str) -> GatewayLLMResponse:
        return GatewayLLMResponse(
            content=json.dumps(payload),
            usage=GatewayUsage(prompt_tokens=11, completion_tokens=7, total_tokens=18),
            model=SUPPORTED_GENERATION_MODEL_IDS[1],
            provider=f"unit_{role}",
        )


@pytest.mark.asyncio
async def test_terminal_critic_transient_salvage_keeps_real_run_and_records_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POLISYOS_N4_TERMINAL_SALVAGE_BACKOFF_BASE_S", "0")
    client = TerminalCriticTransientClient()
    recording_client = dg.RecordingLLMClient(client, model_id=SUPPORTED_GENERATION_MODEL_IDS[1])
    critic = dg.create_critic_agent(recording_client, model_name=SUPPORTED_GENERATION_MODEL_IDS[1])
    bundle = _bundle(
        [
            InterventionSpec(
                intervention_id="tax_credit_alias_probe",
                kind="tax_credit_rate",
                target=_selector(),
                schedule=ScheduleSpec(start_step=0, duration_steps=1),
                params={"rate": Decimal("0.08")},
            )
        ]
    )
    frame = _test_design_problem().to_scientist_problem_frame()

    terminal_start = len(recording_client.calls)
    critique = await critic.critique(bundle, frame, depth="standard")
    assert critique.metadata["generator_path"] == "degraded_mock_fallback"
    critique, critic_path = await dg._salvage_critic_terminal(
        critic=critic,
        bundle=bundle,
        scientist_frame=frame,
        recording_client=recording_client,
        terminal_start=terminal_start,
        current_critique=critique,
        current_path=str(critique.metadata["generator_path"]),
    )

    assert critic_path == "model_generated"
    assert critique.metadata["generator_path"] == "model_generated"
    assert client.critic_prompt_hashes[0] == client.critic_prompt_hashes[1]
    critic_calls = [call for call in recording_client.calls if call.role_hint == "critic"]
    assert [call.status for call in critic_calls] == ["error", "success"]


@pytest.mark.asyncio
async def test_terminal_critic_persistent_failure_stays_degraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POLISYOS_N4_TERMINAL_SALVAGE_BACKOFF_BASE_S", "0")
    client = TerminalCriticTransientClient(persistent_failure=True)
    recording_client = dg.RecordingLLMClient(client, model_id=SUPPORTED_GENERATION_MODEL_IDS[1])
    critic = dg.create_critic_agent(recording_client, model_name=SUPPORTED_GENERATION_MODEL_IDS[1])
    bundle = _bundle(
        [
            InterventionSpec(
                intervention_id="tax_credit_alias_probe",
                kind="tax_credit_rate",
                target=_selector(),
                schedule=ScheduleSpec(start_step=0, duration_steps=1),
                params={"rate": Decimal("0.08")},
            )
        ]
    )
    frame = _test_design_problem().to_scientist_problem_frame()

    terminal_start = len(recording_client.calls)
    critique = await critic.critique(bundle, frame, depth="standard")
    critique, critic_path = await dg._salvage_critic_terminal(
        critic=critic,
        bundle=bundle,
        scientist_frame=frame,
        recording_client=recording_client,
        terminal_start=terminal_start,
        current_critique=critique,
        current_path=str(critique.metadata["generator_path"]),
    )

    assert critic_path == "degraded_mock_fallback"
    assert critique.metadata["generator_path"] == "degraded_mock_fallback"
    critic_calls = [call for call in recording_client.calls if call.role_hint == "critic"]
    assert len(critic_calls) >= 3
    assert all(call.status == "error" for call in critic_calls)


def test_cgf_binding_recovers_legacy_exact_match_rejection() -> None:
    """Test CG binding mechanics with a unit-* reference, not production K_ref."""
    problem = _test_design_problem()
    reference = _unit_credal_reference()
    intervention = InterventionSpec(
        intervention_id="tax_credit_alias_probe",
        kind="tax_credit_rate",
        target=_selector(),
        schedule=ScheduleSpec(start_step=0, duration_steps=1),
        params={
            "rate": Decimal("0.08"),
            "target_world_slot": "global.tax_rate",
            "sign": "decrease",
            "outcome_slots": ["government.balance"],
            "effect_path": ["tax_relief_rate", "global.tax_rate", "government.balance"],
            "estimand": "average_treatment_effect",
        },
        notes=["Payroll tax credit alias for the same tax relief lever."],
    )

    candidates, dispositions = dg._content_bound_candidates(
        design_problem=problem,
        design_problem_ref="sha256:" + "d" * 64,
        bundle=_bundle([intervention]),
        model_id=SUPPORTED_GENERATION_MODEL_IDS[1],
        draft_path="model_generated",
        formalizer_path="model_generated",
        critic_path="model_generated",
        critique_verdict="unit_probe",
        calls=(_llm_call(),),
        repo_root=REPO_ROOT,
        world_model_record_ref=_WORLD_MODEL_RECORD_REF,
        reference=reference,
    )

    assert len(candidates) == 1
    [disposition] = dispositions
    assert disposition.disposition == "shadow_bound"
    assert disposition.selected_relation == "certified-specialization"
    assert disposition.legacy_exact_match == "would_reject"
    assert disposition.certificate_chain.cg1_certificate_id.startswith("cg1_cert_")
    assert disposition.certificate_chain.cg1_content_hash in candidates[0].atom.provenance_refs
    assert candidates[0].atom.status == "candidate_unverified"
    assert candidates[0].atom.operator_kind.trinity_kind == "tax_relief_rate"
    assert (
        candidates[0].atom.direct_effect_bundle.params
        == intervention.model_dump(mode="json")["params"]
    )
    assert candidates[0].atom.normalized_from is not None
    assert candidates[0].atom.normalized_from.original_kind == "tax_credit_rate"
    assert (
        candidates[0].atom.normalized_from.grounding_relation_certificate_id
        == disposition.certificate_chain.cg1_certificate_id
    )


def test_content_bound_candidate_persists_real_l6_refusal_on_cgf_disposition(
    selected_substrate_source_context: Any,
) -> None:
    """The N4 owner records both its CG attempt and the real L6 refusal."""

    problem, context = _current_education_cycle_context(selected_substrate_source_context)
    intervention = InterventionSpec(
        intervention_id="education_teaching_method_probe",
        kind="education_teaching_method",
        target=_selector(),
        schedule=ScheduleSpec(start_step=0, duration_steps=1),
        params={"intensity": Decimal("0.50")},
    )

    candidates, dispositions = dg._content_bound_candidates(
        design_problem=problem,
        design_problem_ref=context.design_problem_ref,
        bundle=_bundle([intervention]),
        model_id=SUPPORTED_GENERATION_MODEL_IDS[1],
        draft_path="model_generated",
        formalizer_path="model_generated",
        critic_path="model_generated",
        critique_verdict="unit_probe",
        calls=(_llm_call(),),
        repo_root=REPO_ROOT,
        world_model_record_ref=context.world_model_record.world_model_record_id,
        reference=_unit_credal_reference(),
        cycle_substrate_context=context,
    )

    assert candidates == ()
    [disposition] = dispositions
    assert disposition.disposition in {
        "novel_cg3",
        "non_binding_abstain",
        "veto_false_analog",
        "unknown_blocked",
    }
    assert disposition.lever_resolution is not None
    assert disposition.lever_resolution.status == "candidate_unbound"
    assert disposition.lever_resolution.reason_code == "knob_operator_unresolved"
    assert disposition.lever_resolution.context_binding_hash == context.context_binding_hash


@pytest.mark.parametrize(
    ("outcome_variable", "candidate_lever_id", "expected_selected_rows"),
    [
        ("education.learning_outcomes", "education.teaching_method", 1),
        ("education.learning_outcomes", "unrelated_candidate_lever", 1),
        ("education.unrepresented_outcome", "education.teaching_method", 0),
    ],
)
def test_v5_source_profile_scopes_n4_to_current_candidate_rows(
    tmp_path: Path,
    outcome_variable: str,
    candidate_lever_id: str,
    expected_selected_rows: int,
) -> None:
    """V5 source presence scopes N4 for empty and nonempty recomputed row sets."""
    from tests._helpers.candidate_cycle_source_profile import (
        build_candidate_cycle_substrate_owner_fixture,
    )

    fixture = build_candidate_cycle_substrate_owner_fixture(
        tmp_path,
        outcome_variable=outcome_variable,
    )
    problem = fixture.problem
    context = fixture.resolved_context_job.context
    source_profile = context.source_profile
    assert source_profile is not None
    assert source_profile.source_currentness_status == "not_established"
    assert len(source_profile.selected_candidate_lever_edge_hashes) == expected_selected_rows
    assert len(context.candidate_levers) == expected_selected_rows
    prompt_slice = dg.derive_lever_space_prompt_slice(
        problem,
        repo_root=fixture.root,
        cycle_substrate_context=context,
    )
    assert prompt_slice.status == "derived"
    assert len(prompt_slice.entries) == expected_selected_rows
    assert context.context_binding_hash in prompt_slice.owner_refs
    assert prompt_slice.source_context_content_hash == context.content_hash
    assert prompt_slice.source_profile_content_hash == source_profile.content_hash
    frame = problem.to_scientist_problem_frame()
    prompt = dg._with_lever_space_prompt_slice(
        frame,
        design_problem=problem,
        lever_space_prompt_slice=prompt_slice,
        cycle_substrate_context=context,
    )
    assert (
        prompt.context["lever_space_prompt_slice_ref"]["content_hash"] == prompt_slice.content_hash
    )
    selected_entries = prompt.success_criteria["lever_space_prompt_slice"]["entries"]
    assert len(selected_entries) == expected_selected_rows
    with pytest.raises(
        dg.DesignGenerationError, match="lever_space_prompt_slice_source_context_missing"
    ):
        dg._with_lever_space_prompt_slice(
            frame, design_problem=problem, lever_space_prompt_slice=prompt_slice
        )
    with pytest.raises(
        dg.DesignGenerationError, match="lever_space_prompt_slice_content_hash_mismatch"
    ):
        dg._with_lever_space_prompt_slice(
            frame,
            design_problem=problem,
            cycle_substrate_context=context,
            lever_space_prompt_slice=prompt_slice.model_copy(
                update={"content_hash": "sha256:" + "e" * 64}
            ),
        )

    # Preserve every real row and its reference, then append one invented
    # world-bound action. A valid digest over the supplied rows is insufficient.
    extra = dg.LeverSpaceSliceEntry(
        operator_kind="invented_action", target_world_slots=("global.tax_rate",)
    )
    forged_rows = (*prompt_slice.entries, extra)
    rewritten = dg._lever_space_prompt_slice_payload(
        design_problem_id=problem.design_problem_id,
        entries=forged_rows,
        owner_refs=prompt_slice.owner_refs,
        source_context_content_hash=context.content_hash,
        source_profile_content_hash=source_profile.content_hash,
    )
    forged = dg.LeverSpacePromptSlice.model_validate(
        {
            **prompt_slice.model_dump(mode="python"),
            "entries": forged_rows,
            "content_hash": dg.gy_content_hash(rewritten),
        }
    )
    with pytest.raises(
        dg.DesignGenerationError, match="lever_space_prompt_slice_candidate_rows_mismatch"
    ):
        dg._with_lever_space_prompt_slice(
            frame,
            design_problem=problem,
            cycle_substrate_context=context,
            lever_space_prompt_slice=forged,
        )

    intervention = InterventionSpec(
        intervention_id="unscoped_empty_v5_probe",
        kind="adaptive_agent",
        target=_selector(),
        schedule=ScheduleSpec(start_step=0, duration_steps=1),
        params={
            "candidate_lever_id": candidate_lever_id,
            "action_space": {"affects": ["education.learning_outcomes"], "type": "continuous"},
            "learning_rate": Decimal("0.01"),
            "observation_space": ["education.learning_outcomes"],
            "stochastic": False,
            "utility": "improve_learning",
        },
    )
    candidates, dispositions = dg._content_bound_candidates(
        design_problem=problem,
        design_problem_ref=context.design_problem_ref,
        bundle=_bundle([intervention]),
        model_id=SUPPORTED_GENERATION_MODEL_IDS[1],
        draft_path="model_generated",
        formalizer_path="model_generated",
        critic_path="model_generated",
        critique_verdict="empty_v5_scope_probe",
        calls=(_llm_call(),),
        repo_root=fixture.root,
        world_model_record_ref=context.world_model_record.world_model_record_id,
        reference=_unit_credal_reference(),
        cycle_substrate_context=context,
    )

    assert candidates == ()
    [disposition] = dispositions
    if expected_selected_rows and candidate_lever_id == "education.teaching_method":
        assert disposition.lever_resolution is not None
        assert disposition.lever_resolution.context_binding_hash == context.context_binding_hash
    else:
        assert disposition.disposition == "unknown_blocked"
        assert disposition.rejected_cause["code"] == "cycle_substrate_candidate_lever_unresolved"
        assert disposition.rejected_cause["resolved_count"] == 0
        assert disposition.rejected_cause["context_binding_hash"] == context.context_binding_hash


def test_formalizer_preserves_a_translated_draft_lever_as_candidate_only() -> None:
    """Keep a draft lever exact when Trinity kind must remain universal."""

    prompt = get_formalizer_prompt()
    normalized_prompt = " ".join(prompt.split())

    assert "params.candidate_lever_id" in prompt
    assert "candidate-only" in prompt
    assert "must not grant grounding or writability authority" in normalized_prompt

    intervention = InterventionSpec(
        intervention_id="candidate_lever_preservation_probe",
        kind="adaptive_agent",
        target=_selector(),
        schedule=ScheduleSpec(start_step=0, duration_steps=1),
        params={
            "candidate_lever_id": "third_shape_owner_lever",
            "action_space": {"affects": ["agents.income"], "type": "continuous"},
            "observation_space": ["agents.skill_level"],
        },
    )
    normalized = formalizer_owner._normalize_trinity_bundle_for_linker(_bundle([intervention]))

    assert (
        normalized.policy_spec.interventions[0].params["candidate_lever_id"]
        == "third_shape_owner_lever"
    )


def test_candidate_lever_id_is_not_cg_relation_authority() -> None:
    """Keep the content-bound resolver ref out of CG semantic evidence."""

    problem = _test_design_problem()
    intervention = InterventionSpec(
        intervention_id="candidate_lever_authority_probe",
        kind="adaptive_agent",
        target=_selector(),
        schedule=ScheduleSpec(start_step=0, duration_steps=1),
        params={
            "candidate_lever_id": "education_teaching_method",
            "action_space": {"affects": ["agents.income"], "type": "continuous"},
            "observation_space": ["agents.skill_level"],
        },
    )

    proposal = dg._grounding_proposal_for_intervention(
        intervention,
        design_problem=problem,
        bundle_ref="sha256:" + "9" * 64,
    )

    assert "education_teaching_method" not in proposal["raw_text"]
    assert "candidate_lever_id" not in proposal.get("signature", {}).get("params", {})


def test_content_bound_candidate_resolves_candidate_lever_id_not_trinity_kind(
    selected_substrate_source_context: Any,
) -> None:
    """Resolve an exact candidate ref while leaving adaptive_agent as Trinity grammar."""

    problem, context = _current_education_cycle_context(selected_substrate_source_context)
    intervention = InterventionSpec(
        intervention_id="education_teaching_method_adaptive_probe",
        kind="adaptive_agent",
        target=_selector(),
        schedule=ScheduleSpec(start_step=0, duration_steps=1),
        params={
            "candidate_lever_id": "education_teaching_method",
            "action_space": {"affects": ["agents.income"], "type": "continuous"},
            "learning_rate": Decimal("0.01"),
            "observation_space": ["agents.skill_level"],
            "stochastic": False,
            "utility": "improve_classroom_quality",
        },
    )

    candidates, dispositions = dg._content_bound_candidates(
        design_problem=problem,
        design_problem_ref=context.design_problem_ref,
        bundle=_bundle([intervention]),
        model_id=SUPPORTED_GENERATION_MODEL_IDS[1],
        draft_path="model_generated",
        formalizer_path="model_generated",
        critic_path="model_generated",
        critique_verdict="unit_probe",
        calls=(_llm_call(),),
        repo_root=REPO_ROOT,
        world_model_record_ref=context.world_model_record.world_model_record_id,
        reference=_unit_credal_reference(),
        cycle_substrate_context=context,
    )

    assert candidates == ()
    [disposition] = dispositions
    assert disposition.lever_resolution is not None
    assert disposition.lever_resolution.lever_id == "education_teaching_method"
    assert disposition.lever_resolution.operator_kind == "education_teaching_method"
    assert disposition.lever_resolution.context_binding_hash == context.context_binding_hash


def test_grounding_adapter_maps_and_omits_unasserted_axes() -> None:
    problem = _test_design_problem()
    intervention = InterventionSpec(
        intervention_id="procurement_countercase",
        kind="procurement_shock_intensity",
        target=_selector(),
        schedule=ScheduleSpec(start_step=0, duration_steps=1),
        params={
            "intensity": Decimal("0.70"),
            "target_world_slot": "cells.distress_score",
        },
    )

    proposal = dg._grounding_proposal_for_intervention(
        intervention,
        design_problem=problem,
        bundle_ref="sha256:" + "e" * 64,
    )

    signature = proposal["signature"]
    assert signature["op"] == "procurement_shock_intensity"
    assert signature["target"] == ["cells.distress_score"]
    assert signature["params"] == {"intensity": Decimal("0.70")}
    for axis in ("sign", "outcome", "scope", "population", "estimand", "effect_path"):
        assert axis not in signature


def test_grounding_adapter_no_slot_prose_fallback_stays_under_specified() -> None:
    problem = _test_design_problem()
    intervention = InterventionSpec(
        intervention_id="bare_tax_credit_probe",
        kind="tax_credit_rate",
        target=_selector(),
        schedule=ScheduleSpec(start_step=0, duration_steps=1),
        params={"rate": Decimal("0.08")},
        notes=["Payroll tax credit for affected firms."],
    )

    proposal = dg._grounding_proposal_for_intervention(
        intervention,
        design_problem=problem,
        bundle_ref="sha256:" + "e" * 64,
    )

    assert "signature" not in proposal
    assert "operator=tax_credit_rate" in proposal["raw_text"]


def test_grounding_adapter_passes_candidate_asserted_axes_verbatim() -> None:
    problem = _test_design_problem()
    intervention = InterventionSpec(
        intervention_id="tax_credit_axis_probe",
        kind="tax_credit_rate",
        target=_selector(),
        schedule=ScheduleSpec(start_step=0, duration_steps=1),
        params={
            "rate": Decimal("0.08"),
            "target_world_slot": "global.tax_rate",
            "sign": "decrease",
            "outcome_slots": ["government.balance"],
            "effect_path": ["tax_relief_rate", "global.tax_rate", "government.balance"],
            "estimand": "average_treatment_effect",
        },
    )

    proposal = dg._grounding_proposal_for_intervention(
        intervention,
        design_problem=problem,
        bundle_ref="sha256:" + "e" * 64,
    )

    signature = proposal["signature"]
    assert signature["sign"] == "decrease"
    assert signature["outcome"] == ["government.balance"]
    assert signature["effect_path"] == [
        "tax_relief_rate",
        "global.tax_rate",
        "government.balance",
    ]
    assert signature["estimand"] == "average_treatment_effect"
    assert signature["params"] == {"rate": Decimal("0.08")}


def test_lever_space_prompt_slice_payload_is_compact_and_hash_bound() -> None:
    slice_payload = dg.LeverSpacePromptSlice(
        status="derived",
        content_hash="sha256:" + "f" * 64,
        entries=(
            dg.LeverSpaceSliceEntry(
                operator_kind="tax_relief_rate",
                aliases=("tax credit",),
                target_world_slots=("global.tax_rate",),
                unit="ratio",
                parameter_key="rate",
                parameter_bounds={"min": 0, "max": 0.5},
                sign_semantics="decrease",
                expected_outcome_slots=("government.balance",),
                effect_path=("tax_relief_rate", "global.tax_rate", "government.balance"),
                source_refs=("repo://owner",),
            ),
        ),
        owner_refs=("repo://owner",),
    )
    frame = _test_design_problem().to_scientist_problem_frame()

    nudged = dg._with_lever_space_prompt_slice(
        frame,
        lever_space_prompt_slice=slice_payload,
    )

    payload = nudged.success_criteria["lever_space_prompt_slice"]
    assert payload["content_hash"] == slice_payload.content_hash
    assert payload["entries"][0]["parameter_bounds"] == {"min": 0, "max": 0.5}
    assert payload["entries"][0]["effect_path"] == [
        "tax_relief_rate",
        "global.tax_rate",
        "government.balance",
    ]
    assert "parameter_domain" not in payload["entries"][0]
    assert nudged.context["lever_space_prompt_slice_ref"] == {
        "content_hash": slice_payload.content_hash,
        "non_constraining": True,
    }


@pytest.mark.asyncio
async def test_drafter_prompt_assembly_carries_slice_and_axis_ontology_nudge() -> None:
    slice_payload = dg.LeverSpacePromptSlice(
        status="derived",
        content_hash="sha256:" + "f" * 64,
        entries=(
            dg.LeverSpaceSliceEntry(
                operator_kind="tax_relief_rate",
                aliases=("tax credit",),
                target_world_slots=("global.tax_rate",),
                unit="ratio",
                parameter_key="rate",
                parameter_bounds={"min": 0, "max": 0.5},
                sign_semantics="decrease",
                expected_outcome_slots=("government.balance",),
                effect_path=("tax_relief_rate", "global.tax_rate", "government.balance"),
                source_refs=("repo://owner",),
            ),
        ),
        owner_refs=("repo://owner",),
    )
    frame = dg._with_lever_space_prompt_slice(
        _test_design_problem().to_scientist_problem_frame(),
        lever_space_prompt_slice=slice_payload,
    )
    client = CaptureDrafterPromptClient()

    await LLMDrafterAgent(client).draft_policy(frame)

    [call] = client.calls
    assert "Grounding axes describe the LEVER MECHANISM" in call["system"]
    assert "`mechanism_type` MUST exactly equal one operator_kind" in call["system"]
    assert "candidate-only vocabulary" in call["system"]
    assert "grounding authority" in call["system"]
    assert "lever_space_prompt_slice" in call["user"]
    assert slice_payload.content_hash in call["user"]
    assert "tax_relief_rate" in call["user"]
    assert "target_world_slots" in call["user"]


@pytest.mark.asyncio
async def test_drafter_shared_parser_accepts_recorded_think_prefixed_json() -> None:
    payload = {
        "draft_id": "draft_think_prefixed_real",
        "problem_frame_ref": "gy_n4_test_problem",
        "narrative": "A real model-authored candidate draft.",
        "interventions": [
            {
                "name": "Candidate tax relief",
                "mechanism_type": "tax_relief_rate",
                "parameters": {"rate": 0.08},
            }
        ],
        "rationale": "Exercise the canonical embedded-JSON parser.",
        "alternatives_considered": ["No intervention"],
        "confidence": 0.72,
    }
    raw_response = "<think>provider-visible reasoning</think>" + json.dumps(payload)

    draft = await LLMDrafterAgent(StaticLLMClient(raw_response)).draft_policy(
        _test_design_problem().to_scientist_problem_frame()
    )

    assert draft.draft_id == "draft_think_prefixed_real"
    assert draft.interventions == payload["interventions"]
    assert draft.raw_llm_response == raw_response


@pytest.mark.asyncio
async def test_drafter_semantically_invalid_object_does_not_use_parse_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "draft_id": "draft_semantically_invalid",
        "problem_frame_ref": "gy_n4_test_problem",
        "narrative": "The extractor can parse this object.",
        "interventions": [],
        "rationale": "Confidence is deliberately invalid.",
        "confidence": "not-a-float",
    }

    async def _unexpected_fallback(*args: object, **kwargs: object) -> DraftResult:
        del args, kwargs
        raise AssertionError("semantic validation was laundered into mock fallback")

    monkeypatch.setattr(
        "polisyos.scientist.agent.drafter_clients.MockDrafterAgent.draft_policy",
        _unexpected_fallback,
    )

    with pytest.raises(ValueError, match="could not convert string to float"):
        await LLMDrafterAgent(StaticLLMClient(json.dumps(payload))).draft_policy(
            _test_design_problem().to_scientist_problem_frame()
        )


@pytest.mark.asyncio
async def test_drafter_uses_mock_fallback_only_when_no_json_object_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fallback_calls = 0
    original_fallback = MockDrafterAgent.draft_policy

    async def _record_fallback(*args: object, **kwargs: object) -> DraftResult:
        nonlocal fallback_calls
        fallback_calls += 1
        return await original_fallback(*args, **kwargs)

    monkeypatch.setattr(MockDrafterAgent, "draft_policy", _record_fallback)

    draft = await LLMDrafterAgent(StaticLLMClient("no object is present")).draft_policy(
        _test_design_problem().to_scientist_problem_frame()
    )

    assert fallback_calls == 1
    assert draft.raw_llm_response is None
    assert draft.draft_id != "draft_semantically_invalid"


@pytest.mark.asyncio
async def test_n4_replay_applies_recorded_effective_config_and_restores_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recording = copy.deepcopy(_recordings()[0])
    expected = dg.EffectiveGenerationRuntimeConfig.model_validate(
        recording["capture_summary"]["effective_runtime_config"]
    )
    environment_fields = {
        "POLISYOS_DRAFTER_PASS_TIMEOUT_S": "17",
        "POLISYOS_DRAFTER_PASS_RETRY_COUNT": "17",
        "POLISYOS_FORMALIZER_LLM_TIMEOUT_S": "17",
        "POLISYOS_FORMALIZER_LLM_RETRIES": "17",
        "POLISYOS_CRITIC_LLM_TIMEOUT_S": "17",
        "POLISYOS_N4_TERMINAL_SALVAGE_RETRIES": "17",
        "POLISYOS_N4_TERMINAL_SALVAGE_BACKOFF_BASE_S": "17",
        "POLISYOS_LLM_GATEWAY_TIMEOUT_S": "17",
        "POLISYOS_LLM_GATEWAY_MAX_RETRIES": "17",
        "POLISYOS_LLM_CACHE_TTL_S": "17",
        "POLISYOS_LLM_CACHE_MAXSIZE": "17",
        "POLISYOS_FORMALIZER_SCHEMA_HEALING_MODE": "strict",
    }
    for key, value in environment_fields.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("POLISYOS_N4_PREWARM_CG1_INDEX", raising=False)
    observed: dict[str, str | None] = {}

    async def _capture_runtime_config(*args: object, **kwargs: object) -> object:
        del args, kwargs
        keys = (*environment_fields, "POLISYOS_N4_PREWARM_CG1_INDEX")
        observed.update({key: os.environ.get(key) for key in keys})
        emitted = expected.model_copy(
            update={
                "drafter_pass_timeout_s": float(os.environ["POLISYOS_DRAFTER_PASS_TIMEOUT_S"]),
                "drafter_pass_retry_count": int(os.environ["POLISYOS_DRAFTER_PASS_RETRY_COUNT"]),
                "formalizer_timeout_s": float(os.environ["POLISYOS_FORMALIZER_LLM_TIMEOUT_S"]),
                "formalizer_retry_count": int(os.environ["POLISYOS_FORMALIZER_LLM_RETRIES"]),
                "critic_timeout_s": float(os.environ["POLISYOS_CRITIC_LLM_TIMEOUT_S"]),
                "terminal_salvage_retry_count": int(
                    os.environ["POLISYOS_N4_TERMINAL_SALVAGE_RETRIES"]
                ),
                "terminal_salvage_backoff_base_s": float(
                    os.environ["POLISYOS_N4_TERMINAL_SALVAGE_BACKOFF_BASE_S"]
                ),
                "gateway_timeout_s": float(os.environ["POLISYOS_LLM_GATEWAY_TIMEOUT_S"]),
                "gateway_max_retries": int(os.environ["POLISYOS_LLM_GATEWAY_MAX_RETRIES"]),
                "prompt_cache_ttl_s": float(os.environ["POLISYOS_LLM_CACHE_TTL_S"]),
                "prompt_cache_maxsize": int(os.environ["POLISYOS_LLM_CACHE_MAXSIZE"]),
                "cg1_index_prewarm_enabled": (
                    os.environ.get("POLISYOS_N4_PREWARM_CG1_INDEX", "0") == "1"
                ),
            }
        )
        return SimpleNamespace(effective_runtime_config=emitted)

    monkeypatch.setattr(
        contract,
        "generate_design_candidates_under_a",
        _capture_runtime_config,
    )

    result = await contract._run_live_generation(REPO_ROOT, recording=recording)

    assert result.effective_runtime_config == expected
    assert observed == {
        "POLISYOS_DRAFTER_PASS_TIMEOUT_S": "300.0",
        "POLISYOS_DRAFTER_PASS_RETRY_COUNT": "3",
        "POLISYOS_FORMALIZER_LLM_TIMEOUT_S": "300.0",
        "POLISYOS_FORMALIZER_LLM_RETRIES": "5",
        "POLISYOS_CRITIC_LLM_TIMEOUT_S": "300.0",
        "POLISYOS_N4_TERMINAL_SALVAGE_RETRIES": "2",
        "POLISYOS_N4_TERMINAL_SALVAGE_BACKOFF_BASE_S": "10.0",
        "POLISYOS_LLM_GATEWAY_TIMEOUT_S": "300.0",
        "POLISYOS_LLM_GATEWAY_MAX_RETRIES": "3",
        "POLISYOS_LLM_CACHE_TTL_S": "300.0",
        "POLISYOS_LLM_CACHE_MAXSIZE": "128",
        "POLISYOS_FORMALIZER_SCHEMA_HEALING_MODE": "audit",
        "POLISYOS_N4_PREWARM_CG1_INDEX": "1",
    }
    assert {key: os.environ.get(key) for key in environment_fields} == environment_fields
    assert "POLISYOS_N4_PREWARM_CG1_INDEX" not in os.environ


@pytest.mark.asyncio
@pytest.mark.parametrize("corruption", ["missing", "invalid"])
async def test_n4_replay_refuses_missing_or_invalid_recorded_effective_config(
    monkeypatch: pytest.MonkeyPatch,
    corruption: str,
) -> None:
    recording = copy.deepcopy(_recordings()[0])
    if corruption == "missing":
        recording["capture_summary"].pop("effective_runtime_config")
    else:
        recording["capture_summary"]["effective_runtime_config"]["formalizer_retry_count"] = (
            "not-an-integer"
        )
    recording["recording_content_hash"] = contract.gy_content_hash(
        {key: value for key, value in recording.items() if key != "recording_content_hash"}
    )
    called = False

    async def _must_not_run(*args: object, **kwargs: object) -> object:
        nonlocal called
        del args, kwargs
        called = True
        return object()

    monkeypatch.setattr(contract, "generate_design_candidates_under_a", _must_not_run)

    with pytest.raises(RuntimeError, match="recorded_effective_runtime_config"):
        await contract._run_live_generation(REPO_ROOT, recording=recording)

    assert called is False


@pytest.mark.asyncio
async def test_n4_replay_refuses_tampered_recorded_config_before_owner_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recording = copy.deepcopy(_recordings()[0])
    recording["capture_summary"]["effective_runtime_config"]["formalizer_retry_count"] -= 1
    called = False

    async def _must_not_run(*args: object, **kwargs: object) -> object:
        nonlocal called
        del args, kwargs
        called = True
        return object()

    monkeypatch.setattr(contract, "generate_design_candidates_under_a", _must_not_run)

    with pytest.raises(RuntimeError, match="recording_content_hash_mismatch"):
        await contract._run_live_generation(REPO_ROOT, recording=recording)

    assert called is False


@pytest.mark.asyncio
async def test_n4_replay_refuses_omitted_recorded_runtime_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recording = copy.deepcopy(_recordings()[0])
    recording["capture_summary"]["effective_runtime_config"].pop("cg1_index_prewarm_enabled")
    recording["recording_content_hash"] = contract.gy_content_hash(
        {key: value for key, value in recording.items() if key != "recording_content_hash"}
    )
    called = False

    async def _must_not_run(*args: object, **kwargs: object) -> object:
        nonlocal called
        del args, kwargs
        called = True
        return object()

    monkeypatch.setattr(contract, "generate_design_candidates_under_a", _must_not_run)

    with pytest.raises(RuntimeError, match="recorded_effective_runtime_config_input_missing"):
        await contract._run_live_generation(REPO_ROOT, recording=recording)

    assert called is False


@pytest.mark.asyncio
async def test_n4_replay_refuses_owner_emitted_effective_config_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recording = copy.deepcopy(_recordings()[0])
    expected = dg.EffectiveGenerationRuntimeConfig.model_validate(
        recording["capture_summary"]["effective_runtime_config"]
    )

    async def _emit_drift(*args: object, **kwargs: object) -> object:
        del args, kwargs
        return SimpleNamespace(
            effective_runtime_config=expected.model_copy(
                update={"formalizer_retry_count": expected.formalizer_retry_count - 1}
            )
        )

    monkeypatch.setattr(contract, "generate_design_candidates_under_a", _emit_drift)

    with pytest.raises(RuntimeError, match="recorded_effective_runtime_config_drift"):
        await contract._run_live_generation(REPO_ROOT, recording=recording)


def test_n4_current_wmr_identity_rebuilds_without_reusing_snapshot_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recompute twice against real owner inputs without claiming retained scratch."""
    from polisyos.runtime.quality import intervention_substrate as substrate

    build = substrate.production_composed_world_model_record
    workspaces: list[Path] = []

    def observe(root: Path, *, workspace_dir: Path | None = None) -> Any:
        assert root.resolve() == REPO_ROOT.resolve()
        assert workspace_dir is not None and workspace_dir.is_dir()
        assert not workspace_dir.resolve().is_relative_to(REPO_ROOT.resolve())
        assert not any(workspace_dir.iterdir())
        workspaces.append(workspace_dir)
        return build(root, workspace_dir=workspace_dir)

    monkeypatch.setattr(substrate, "production_composed_world_model_record", observe)
    first = contract._resolve_current_wmr_owner_projection(REPO_ROOT)
    second = contract._resolve_current_wmr_owner_projection(REPO_ROOT)
    assert first == second
    assert len(workspaces) == len(set(workspaces)) == 2
    assert all(not workspace.exists() for workspace in workspaces)


def test_n4_replay_and_synthetic_probe_share_a_live_world_until_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both generation paths must read the selected native world before it closes."""
    roots: set[Path] = set()
    reads: list[str] = []
    probes: list[str] = []
    probe = contract._synthetic_cg3_handoff_probe

    def refuse_reference(root: Path, *, world_model_record: Any = None) -> None:
        assert root.resolve() == REPO_ROOT.resolve()
        assert world_model_record is not None
        native = Path(world_model_record.fabric_world_ref.snapshot_root)
        assert native.is_dir() and not native.resolve().is_relative_to(REPO_ROOT.resolve())
        roots.add(native)
        reads.append(world_model_record.world_model_record_id)
        raise ValueError("test_reference_withheld")

    def observe_probe(root: Path, recording: dict[str, Any], world: Any) -> Any:
        assert reads and set(reads) == {recording["world_model_record_ref"]}
        probes.append(recording["world_model_record_ref"])
        reads.clear()
        return probe(root, recording, world)

    monkeypatch.setattr(dg, "build_credal_reference", refuse_reference)
    monkeypatch.setattr(contract, "_synthetic_cg3_handoff_probe", observe_probe)
    with pytest.raises(dg.DesignGenerationError, match="credal_reference_unavailable") as caught:
        contract.build_live_payload(REPO_ROOT)
    assert str(caught.value.__cause__) == "test_reference_withheld"
    assert reads == probes and len(probes) == 1
    assert len(roots) == 1 and not next(iter(roots)).exists()


def test_n4_current_wmr_rebind_preserves_historical_recording_and_raw_bytes() -> None:
    historical = copy.deepcopy(_recordings()[0])
    historical_before = copy.deepcopy(historical)
    owner_projection = {
        "schema_version": "policyos.runtime.world_model_record.v1",
        "world_model_record_id": "world_model_record_11c3b1cb30a20018",
        "world_model_record_content_hash": "sha256:11c3b1cb30a20018" + "1" * 48,
        "producer_ref": (
            "polisyos.runtime.quality.data_state_substrate."
            "build_production_data_state_world_model_record"
        ),
    }

    [reissued], receipt = contract._reissue_recordings_to_current_wmr(
        [historical],
        owner_projection=owner_projection,
    )

    assert historical == historical_before
    assert capture._parse_args([]).world_model_record_ref is None
    assert (
        capture._resolve_capture_world_model_record_ref(
            owner_projection,
            requested=None,
        )
        == owner_projection["world_model_record_id"]
    )
    with pytest.raises(
        RuntimeError,
        match="gy_n4_capture_world_model_record_ref_not_current",
    ):
        capture._resolve_capture_world_model_record_ref(
            owner_projection,
            requested="world_model_record_a258fda4b7ceffd0",
        )
    assert reissued["world_model_record_ref"] == owner_projection["world_model_record_id"]
    assert reissued["recording_content_hash"] != historical["recording_content_hash"]
    assert reissued["response"] == historical["response"]
    assert reissued["responses"] == historical["responses"]
    assert reissued["capture_summary"] == historical["capture_summary"]
    assert receipt["recordings"] == [
        {
            "historical_recording_content_hash": historical["recording_content_hash"],
            "historical_world_model_record_ref": historical["world_model_record_ref"],
            "preserved_non_wmr_projection_hash": contract.gy_content_hash(
                {
                    key: value
                    for key, value in historical.items()
                    if key not in {"recording_content_hash", "world_model_record_ref"}
                }
            ),
            "recording_id": historical["recording_id"],
            "reissued_recording_content_hash": reissued["recording_content_hash"],
            "reissued_world_model_record_ref": owner_projection["world_model_record_id"],
        }
    ]
    contract._validate_recording_fixture(reissued)


def test_n4_current_wmr_rebind_rejects_forged_owner_projection() -> None:
    historical = copy.deepcopy(_recordings()[0])
    owner_projection = {
        "schema_version": "policyos.runtime.world_model_record.v1",
        "world_model_record_id": "world_model_record_11c3b1cb30a20018",
        "world_model_record_content_hash": "sha256:11c3b1cb30a20018" + "1" * 48,
        "producer_ref": "owner.current",
    }
    _reissued, receipt = contract._reissue_recordings_to_current_wmr(
        [historical],
        owner_projection=owner_projection,
    )
    forged = copy.deepcopy(receipt)
    forged["owner_projection"]["world_model_record_id"] = "world_model_record_ffffffffffffffff"
    forged["owner_projection"]["world_model_record_content_hash"] = "sha256:" + "f" * 64
    forged["owner_projection_content_hash"] = contract.gy_content_hash(forged["owner_projection"])
    forged["content_hash"] = contract.gy_content_hash(
        {key: value for key, value in forged.items() if key != "content_hash"}
    )

    issues = contract._current_wmr_reissue_receipt_issues(
        {"current_wmr_reissue_receipt": forged},
        [historical],
        owner_projection=owner_projection,
    )

    assert {issue["code"] for issue in issues} == {
        "current_wmr_reissue_receipt_owner_projection_drift"
    }


def test_n4_current_wmr_rebind_rejects_non_wmr_drift() -> None:
    historical = copy.deepcopy(_recordings()[0])
    reissued = copy.deepcopy(historical)
    reissued["world_model_record_ref"] = "world_model_record_11c3b1cb30a20018"
    reissued["model_id"] = "forged-model"
    reissued["recording_content_hash"] = contract.gy_content_hash(
        {key: value for key, value in reissued.items() if key != "recording_content_hash"}
    )

    with pytest.raises(RuntimeError, match="gy_n4_current_wmr_reissue_non_wmr_drift"):
        contract._assert_wmr_only_recording_reissue(historical, reissued)


def test_n4_current_wmr_rebind_rejects_raw_response_tamper() -> None:
    tampered = copy.deepcopy(_recordings()[0])
    tampered["responses"][0]["raw_response"] += "\n"
    owner_projection = {
        "schema_version": "policyos.runtime.world_model_record.v1",
        "world_model_record_id": "world_model_record_11c3b1cb30a20018",
        "world_model_record_content_hash": "sha256:11c3b1cb30a20018" + "1" * 48,
        "producer_ref": "owner.current",
    }

    with pytest.raises(RuntimeError, match="gy_n4_recording_raw_response_hash_mismatch"):
        contract._reissue_recordings_to_current_wmr(
            [tampered],
            owner_projection=owner_projection,
        )


@pytest.mark.parametrize(
    ("recordings", "expected_error"),
    [
        ([], "gy_n4_replay_recording_denominator_missing"),
        (["not-a-recording"], "gy_n4_recording_member_invalid:0"),
    ],
)
def test_n4_recording_fixture_denominator_fails_closed(
    tmp_path: Path,
    recordings: list[object],
    expected_error: str,
) -> None:
    fixture_path = tmp_path / contract.RECORDING_FIXTURE_PATH
    fixture_path.parent.mkdir(parents=True)
    fixture_path.write_text(
        json.dumps({"recordings": recordings}),
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match=expected_error):
        contract._load_recordings(tmp_path)


@pytest.mark.parametrize("recordings", [[], ["not-a-recording"]])
def test_n4_validate_rejects_stale_payload_when_recording_denominator_is_invalid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recordings: list[object],
) -> None:
    fixture_path = tmp_path / contract.RECORDING_FIXTURE_PATH
    fixture_path.parent.mkdir(parents=True)
    fixture_path.write_text(
        json.dumps({"recordings": recordings}),
        encoding="utf-8",
    )
    artifact_path = tmp_path / contract.OUTPUT_PATH
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_path.write_text(
        json.dumps(
            {
                "behavioral_mutations": [
                    {"mutation_id": mutation_id, "status": "red"}
                    for mutation_id in (
                        "recorded_raw_response_hash_mismatch",
                        "exact_match_restored_rejects_cgf_payoff",
                        "adapter_authored_axis_injected",
                        "normalization_warrant_dropped",
                        "disposition_diverges_from_certificate_verdict",
                    )
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        contract,
        "validate_payload",
        lambda _payload: {"status": "pass", "issues": [], "outputs": []},
    )
    monkeypatch.setattr(contract, "_frozen_payoff_receipt_issues", lambda _payload: [])
    monkeypatch.setattr(contract, "_mutation_reports", lambda _payload: [])

    report = contract.validate(tmp_path)

    assert report["status"] == "fail"
    assert {
        "recording_fixture_integrity_failed",
        "current_wmr_reissue_receipt_verification_blocked",
    }.issubset({issue["code"] for issue in report["issues"]})


def test_n4_capture_module_import_has_no_runtime_environment_side_effects() -> None:
    probe_environment = {
        key: value for key, value in os.environ.items() if key not in capture.DEFAULT_ENV
    }
    probe_environment.update(
        {
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": f"{REPO_ROOT / 'src'}:{REPO_ROOT}",
        }
    )
    probe = (
        "import json, os\n"
        f"keys = {list(capture.DEFAULT_ENV)!r}\n"
        "before = {key: os.environ.get(key) for key in keys}\n"
        "import tools.quality.validation.capture_layer3_gy_design_generation_replay\n"
        "after = {key: os.environ.get(key) for key in keys}\n"
        "print(json.dumps({'before': before, 'after': after}, sort_keys=True))\n"
    )

    completed = subprocess.run(
        (sys.executable, "-c", probe),
        cwd=REPO_ROOT,
        env=probe_environment,
        text=True,
        capture_output=True,
        timeout=120,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    observed = json.loads(completed.stdout)
    assert observed["before"] == dict.fromkeys(capture.DEFAULT_ENV)
    assert observed["after"] == observed["before"]


def test_drafter_parser_source_flip_runs_rederive_and_restores_bytes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source_path = tmp_path / "src/polisyos/scientist/agent/drafter_clients.py"
    source_path.parent.mkdir(parents=True)
    original = (
        b"def probe(content):\n"
        b"    try:\n"
        b"        data = extract_llm_json_object(content)\n"
        b"    except json.JSONDecodeError:\n"
        b"        return None\n"
        b"    return data\n"
    )
    source_path.write_bytes(original)
    calls: list[tuple[str, ...]] = []
    timeouts: list[object] = []

    def _completed(args: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[str]:
        timeouts.append(kwargs.get("timeout"))
        calls.append(args)
        return subprocess.CompletedProcess(
            args=args,
            returncode=1,
            stdout=json.dumps(
                {
                    "status": "fail",
                    "issues": [
                        {"code": "positive_generation_not_generated", "index": 0},
                        {"code": "positive_grounding_denominator_missing"},
                    ],
                    "generation_terminal_evidence": [
                        {
                            "index": 0,
                            "status": "generation_unavailable",
                            "degraded_reasons": ["drafter_degraded_mock_fallback"],
                        }
                    ],
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(contract.subprocess, "run", _completed)

    result = contract._run_drafter_parser_source_flip(tmp_path)

    assert result["result"] == "RED"
    assert result["proof"]["issue_code_counts"] == {
        "positive_generation_not_generated": 1,
        "positive_grounding_denominator_missing": 1,
    }
    assert result["proof"]["terminal_reason_observed"] is True
    assert any("--rederive-audit" in args for args in calls)
    assert len(calls) == 1
    assert timeouts == [3600]
    assert source_path.read_bytes() == original


def test_n4_recording_leaf_hash_classifies_before_envelope_hash() -> None:
    recording = copy.deepcopy(_recordings()[0])
    recording["responses"][0]["raw_response"] += "\n"

    with pytest.raises(RuntimeError, match="gy_n4_recording_raw_response_hash_mismatch"):
        contract._validate_recording_fixture(recording)


def test_n4_recording_envelope_still_rejects_rehashed_leaf_tamper() -> None:
    recording = copy.deepcopy(_recordings()[0])
    response = recording["responses"][0]
    response["raw_response"] += "\n"
    response["raw_response_hash"] = contract.gy_content_hash(response["raw_response"])

    with pytest.raises(RuntimeError, match="gy_n4_recording_content_hash_mismatch"):
        contract._validate_recording_fixture(recording)


def test_n4_recorded_response_mutation_report_is_precisely_red() -> None:
    [report] = contract._recording_fixture_mutation_reports(_recordings())

    assert report == {
        "mutation_id": "recorded_raw_response_hash_mismatch",
        "status": "red",
        "issue_codes": ["gy_n4_recording_raw_response_hash_mismatch"],
    }


def test_n4_frozen_receipt_accepts_coherent_non_july_disposition_split() -> None:
    payload = _alternate_honest_frozen_receipt_payload()

    assert contract._frozen_payoff_receipt_issues(payload) == []


def test_n4_frozen_receipt_rejects_incoherent_full_denominator() -> None:
    payload = _alternate_honest_frozen_receipt_payload()
    payload["recording_set_coverage"]["grounding_summary"]["total_candidates"] = 4
    payload["frozen_payoff_receipt"] = contract._build_frozen_payoff_receipt(payload)

    issue_codes = {item["code"] for item in contract._frozen_payoff_receipt_issues(payload)}

    assert "frozen_receipt_payoff_summary_drift" in issue_codes


def test_n4_frozen_receipt_static_claims_are_verified() -> None:
    payload = _alternate_honest_frozen_receipt_payload()
    payload["frozen_payoff_receipt"]["mode"] = "decorative"

    assert "frozen_payoff_receipt_mode_drift" in {
        item["code"] for item in contract._frozen_payoff_receipt_issues(payload)
    }


def test_n4_frozen_receipt_rejects_same_id_payoff_tamper() -> None:
    payload = _alternate_honest_frozen_receipt_payload()
    payload["grounding_payoff"]["payoff_shadow_bindings_legacy_rejected"][0]["cg1_content_hash"] = (
        "sha256:" + "f" * 64
    )
    payload["frozen_payoff_receipt"] = contract._build_frozen_payoff_receipt(payload)

    assert "frozen_receipt_shadow_binding_payoff_drift" in {
        item["code"] for item in contract._frozen_payoff_receipt_issues(payload)
    }


def test_n4_frozen_receipt_rejects_extra_payoff_authority_field() -> None:
    payload = _alternate_honest_frozen_receipt_payload()
    payload["grounding_payoff"]["promotion_allowed"] = True
    payload["frozen_payoff_receipt"] = contract._build_frozen_payoff_receipt(payload)

    assert "frozen_receipt_payoff_envelope_drift" in {
        item["code"] for item in contract._frozen_payoff_receipt_issues(payload)
    }


def test_n4_frozen_receipt_rejects_legacy_singular_result_sibling() -> None:
    payload = _alternate_honest_frozen_receipt_payload()
    payload["generation_result"] = copy.deepcopy(payload["generation_results"][0])
    payload["frozen_payoff_receipt"] = contract._build_frozen_payoff_receipt(payload)

    assert "legacy_singular_generation_result_present" in {
        item["code"] for item in contract.validate_payload(payload)["issues"]
    }


def test_generation_result_rejects_independent_producer_denominator_drift() -> None:
    payload = json.loads((REPO_ROOT / contract.OUTPUT_PATH).read_text(encoding="utf-8"))[
        "generation_results"
    ][0]
    payload["diversity_report"]["candidate_count"] += 1

    with pytest.raises(ValueError, match="producer_candidate_denominator_drift"):
        dg.GenerationUnderAResult.model_validate(payload)


def test_n4_producer_denominator_mutation_is_causal_on_green_base() -> None:
    payload = json.loads((REPO_ROOT / contract.OUTPUT_PATH).read_text(encoding="utf-8"))
    payload.pop("generation_result", None)
    payload["source_flip_mutation_harness"] = {
        "mode": "--source-flip-mutations",
        "mutation_ids": list(contract.N4_SOURCE_FLIP_MUTATION_IDS),
        "property": "patch_source_then_causal_red_then_restore_exact_bytes",
    }
    if "prompt_size_gate" not in payload:
        payload["diagnostic_projection"] = contract._FROZEN_DIAGNOSTIC_PROJECTION
        payload["prompt_size_gate"] = contract._prompt_size_gate(payload["generation_results"])
    assert contract.validate_payload(payload)["status"] == "pass"

    contract._mutate_producer_candidate_denominator(payload)
    mutated = contract.validate_payload(payload)

    assert mutated["status"] == "fail"
    assert any(
        item["code"] == "generation_result_invalid"
        and "producer_candidate_denominator_drift" in str(item.get("error"))
        for item in mutated["issues"]
    )


def test_n4_write_adds_receipt_and_excludes_wall_time_from_bytes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = _alternate_honest_frozen_receipt_payload()
    payload.pop("frozen_payoff_receipt")
    payload["generation_results"][0]["llm_calls"] = [{"wall_seconds": 1.25}]
    payload["generation_results"][0]["effective_runtime_config"] = {
        "cg1_index_prewarm_wall_seconds": 2.5,
        "prompt_size_estimate": _valid_prompt_size_estimate(),
    }
    payload["generation_results"][0]["candidates"][0]["provenance"] = {
        "parsed_candidate": {
            "params": {
                "wall_seconds": 17.0,
                "prompt_size_estimate": "semantic-domain-parameter",
            }
        }
    }
    payload["wall_time_seconds"] = 3.75
    monkeypatch.setattr(contract, "build_live_payload", lambda _repo_root: copy.deepcopy(payload))

    contract.write(tmp_path)
    output_path = tmp_path / contract.OUTPUT_PATH
    first = output_path.read_bytes()
    written = json.loads(first)
    assert written["frozen_payoff_receipt"]["content_hash"] == contract._frozen_receipt_hash(
        written
    )
    assert "wall_seconds" not in written["generation_results"][0]["llm_calls"][0]
    assert (
        "cg1_index_prewarm_wall_seconds"
        not in (written["generation_results"][0]["effective_runtime_config"])
    )
    assert (
        "prompt_size_estimate" not in (written["generation_results"][0]["effective_runtime_config"])
    )
    assert "wall_time_seconds" not in written
    assert (
        written["generation_results"][0]["candidates"][0]["provenance"]["parsed_candidate"][
            "params"
        ]["wall_seconds"]
        == 17.0
    )
    assert (
        written["generation_results"][0]["candidates"][0]["provenance"]["parsed_candidate"][
            "params"
        ]["prompt_size_estimate"]
        == "semantic-domain-parameter"
    )

    payload["generation_results"][0]["llm_calls"][0]["wall_seconds"] = 99.75
    payload["generation_results"][0]["effective_runtime_config"][
        "cg1_index_prewarm_wall_seconds"
    ] = 88.5
    payload["wall_time_seconds"] = 77.25
    contract.write(tmp_path)

    assert output_path.read_bytes() == first

    first_receipt_hash = written["frozen_payoff_receipt"]["content_hash"]
    payload["generation_results"][0]["candidates"][0]["provenance"]["parsed_candidate"]["params"][
        "wall_seconds"
    ] = 18.0
    contract.write(tmp_path)
    semantic_change = json.loads(output_path.read_bytes())

    assert output_path.read_bytes() != first
    assert semantic_change["frozen_payoff_receipt"]["content_hash"] != first_receipt_hash


def test_n4_prompt_size_gate_accepts_live_and_frozen_diagnostic_shapes() -> None:
    results = [
        {
            "effective_runtime_config": {
                "prompt_size_estimate": {
                    "frame_without_slice_chars": 1000,
                    "frame_with_slice_chars": 1200,
                    "slice_added_chars": 200,
                    "frame_without_slice_estimated_tokens": 250,
                    "frame_with_slice_estimated_tokens": 300,
                    "slice_added_estimated_tokens": 50,
                }
            }
        }
    ]
    live = {
        "diagnostic_projection": contract._FROZEN_DIAGNOSTIC_PROJECTION,
        "generation_results": results,
        "prompt_size_gate": contract._prompt_size_gate(results),
    }

    assert contract._prompt_size_projection_issues(live, results) == []
    frozen = contract._artifact_stable_payload(live)
    assert (
        contract._prompt_size_projection_issues(
            frozen,
            frozen["generation_results"],
        )
        == []
    )


def test_n4_prompt_size_gate_rejects_live_oversize_slice() -> None:
    results = [
        {
            "effective_runtime_config": {
                "prompt_size_estimate": {
                    "frame_without_slice_chars": 1000,
                    "frame_with_slice_chars": 6200,
                    "slice_added_chars": 5200,
                    "frame_without_slice_estimated_tokens": 250,
                    "frame_with_slice_estimated_tokens": 1550,
                    "slice_added_estimated_tokens": 1300,
                }
            }
        }
    ]
    payload = {
        "diagnostic_projection": contract._FROZEN_DIAGNOSTIC_PROJECTION,
        "generation_results": results,
        "prompt_size_gate": contract._prompt_size_gate(results),
    }

    assert "prompt_size_gate_not_pass" in {
        item["code"] for item in contract._prompt_size_projection_issues(payload, results)
    }


def test_n4_prompt_size_gate_rejects_inconsistent_self_attested_slice() -> None:
    results = [
        {
            "effective_runtime_config": {
                "prompt_size_estimate": {
                    "frame_without_slice_chars": 1000,
                    "frame_with_slice_chars": 6200,
                    "slice_added_chars": 200,
                    "frame_without_slice_estimated_tokens": 250,
                    "frame_with_slice_estimated_tokens": 1550,
                    "slice_added_estimated_tokens": 50,
                }
            }
        }
    ]
    payload = {
        "diagnostic_projection": contract._FROZEN_DIAGNOSTIC_PROJECTION,
        "generation_results": results,
        "prompt_size_gate": contract._prompt_size_gate(results),
    }

    assert "prompt_size_measurement_inconsistent" in {
        item["code"] for item in contract._prompt_size_projection_issues(payload, results)
    }


@pytest.mark.parametrize(
    ("target", "replacement"),
    [
        ("gate_limit", 5000.0),
        ("gate_boolean", 1),
        ("projection_limit", 5000.0),
    ],
)
def test_n4_prompt_size_frozen_projection_rejects_python_equality_aliases(
    target: str,
    replacement: object,
) -> None:
    live = _live_payload_for_frozen(_alternate_honest_frozen_receipt_payload())
    frozen = contract._artifact_stable_payload(live)
    if target == "gate_limit":
        frozen["prompt_size_gate"]["limit_slice_added_chars"] = replacement
    elif target == "gate_boolean":
        frozen["prompt_size_gate"]["within_limit_by_index"][0] = replacement
    else:
        frozen["diagnostic_projection"]["prompt_slice_limit_chars"] = replacement

    issues = contract._prompt_size_projection_issues(
        frozen,
        frozen["generation_results"],
    )

    assert issues


def test_n4_prompt_size_measurement_is_bound_to_actual_frames() -> None:
    problem = _test_design_problem()
    lever_slice = _lane0_prompt_slice()
    base_frame = dg._with_generation_cycle_revision_context(
        problem.to_scientist_problem_frame(),
        design_problem=problem,
    )
    sliced_frame = dg._with_lever_space_prompt_slice(
        base_frame,
        lever_space_prompt_slice=lever_slice,
    )
    real_measurement = dg._prompt_size_estimate(base_frame, sliced_frame)

    assert (
        contract._prompt_size_actual_frame_issue(
            design_problem=problem,
            lever_space_prompt_slice=lever_slice,
            emitted=real_measurement,
        )
        is None
    ), "prompt_size_measurement_not_actual_frames"
    issue = contract._prompt_size_actual_frame_issue(
        design_problem=problem,
        lever_space_prompt_slice=lever_slice,
        emitted=dg.PromptSizeEstimate(),
    )
    assert issue is not None
    assert issue["code"] == "prompt_size_measurement_not_actual_frames"


def test_n4_prompt_size_measurement_excludes_prompt_local_created_at() -> None:
    problem = _test_design_problem()
    lever_slice = _lane0_prompt_slice()
    original = problem.to_scientist_problem_frame()
    short_timestamp = replace(
        original,
        created_at=datetime(2026, 7, 12, 12, 0, 0, 1, tzinfo=UTC),
    )
    long_timestamp = replace(
        original,
        created_at=datetime(2026, 7, 12, 12, 0, 0, 123456, tzinfo=UTC),
    )

    short_measurement = dg._prompt_size_estimate(
        short_timestamp,
        dg._with_lever_space_prompt_slice(
            short_timestamp,
            lever_space_prompt_slice=lever_slice,
        ),
    )
    long_measurement = dg._prompt_size_estimate(
        long_timestamp,
        dg._with_lever_space_prompt_slice(
            long_timestamp,
            lever_space_prompt_slice=lever_slice,
        ),
    )

    assert short_measurement == long_measurement


def test_n4_prompt_size_actual_frame_binding_rejects_absolute_width_shift() -> None:
    problem = _test_design_problem()
    lever_slice = _lane0_prompt_slice()
    base_frame = dg._with_generation_cycle_revision_context(
        problem.to_scientist_problem_frame(),
        design_problem=problem,
    )
    sliced_frame = dg._with_lever_space_prompt_slice(
        base_frame,
        lever_space_prompt_slice=lever_slice,
    )
    measured = dg._prompt_size_estimate(base_frame, sliced_frame)
    shifted_without = measured.frame_without_slice_chars + 1
    shifted_with = measured.frame_with_slice_chars + 1
    timestamp_width_shift = measured.model_copy(
        update={
            "frame_without_slice_chars": shifted_without,
            "frame_with_slice_chars": shifted_with,
            "frame_without_slice_estimated_tokens": (shifted_without + 3) // 4,
            "frame_with_slice_estimated_tokens": (shifted_with + 3) // 4,
        }
    )

    issue = contract._prompt_size_actual_frame_issue(
        design_problem=problem,
        lever_space_prompt_slice=lever_slice,
        emitted=timestamp_width_shift,
    )
    assert issue is not None
    assert issue["code"] == "prompt_size_measurement_not_actual_frames"
    slice_lie = timestamp_width_shift.model_copy(
        update={
            "slice_added_chars": timestamp_width_shift.slice_added_chars - 1,
        }
    )
    issue = contract._prompt_size_actual_frame_issue(
        design_problem=problem,
        lever_space_prompt_slice=lever_slice,
        emitted=slice_lie,
    )
    assert issue is not None
    assert issue["code"] == "prompt_size_measurement_not_actual_frames"


def test_n4_build_live_payload_binds_prompt_size_to_actual_frames(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    recording = {
        "design_problem_id": "gy_n4_prompt_size_emission_probe",
        "domain": "prompt_size_emission_probe",
    }
    monkeypatch.setattr(contract, "_load_recordings", lambda _repo_root: [recording])
    from contextlib import nullcontext

    replay_world = SimpleNamespace(projection={"owner": "separately_verified_test_seam"})
    monkeypatch.setattr(contract, "current_replay_world", lambda _root: nullcontext(replay_world))
    monkeypatch.setattr(
        contract,
        "_reissue_recordings_to_current_wmr",
        lambda recordings, *, owner_projection: (
            recordings,
            {"owner_projection": owner_projection},
        ),
    )

    async def _measured_result(*args: object, **kwargs: object) -> object:
        del args, kwargs
        problem = contract._design_problem(recording)
        lever_slice = _lane0_prompt_slice()
        base_frame = dg._with_generation_cycle_revision_context(
            problem.to_scientist_problem_frame(),
            design_problem=problem,
        )
        sliced_frame = dg._with_lever_space_prompt_slice(
            base_frame,
            lever_space_prompt_slice=lever_slice,
        )
        return SimpleNamespace(
            lever_space_prompt_slice=lever_slice,
            effective_runtime_config=SimpleNamespace(
                prompt_size_estimate=dg._prompt_size_estimate(base_frame, sliced_frame),
            ),
        )

    monkeypatch.setattr(contract, "_run_live_generation", _measured_result)

    def _emission_path_reached(*args: object, **kwargs: object) -> object:
        del args, kwargs
        raise RuntimeError("prompt_size_emission_path_reached")

    monkeypatch.setattr(
        contract,
        "_synthetic_cg3_handoff_probe",
        _emission_path_reached,
    )

    with pytest.raises(RuntimeError, match="prompt_size_emission_path_reached"):
        contract.build_live_payload(tmp_path)


def test_n4_prompt_size_gate_mutation_is_causal() -> None:
    payload = json.loads((REPO_ROOT / contract.OUTPUT_PATH).read_text(encoding="utf-8"))
    payload.pop("generation_result", None)
    payload["source_flip_mutation_harness"] = {
        "mode": "--source-flip-mutations",
        "mutation_ids": list(contract.N4_SOURCE_FLIP_MUTATION_IDS),
        "property": "patch_source_then_causal_red_then_restore_exact_bytes",
    }
    if "prompt_size_gate" not in payload:
        payload["diagnostic_projection"] = contract._FROZEN_DIAGNOSTIC_PROJECTION
        payload["prompt_size_gate"] = contract._prompt_size_gate(payload["generation_results"])
    assert contract.validate_payload(payload)["status"] == "pass"

    contract._mutate_prompt_size_gate(payload)
    mutated = contract.validate_payload(payload)

    assert mutated["status"] == "fail"
    assert "prompt_size_gate_drift" in {
        item["code"] for item in mutated["issues"]
    } or "prompt_size_gate_frozen_drift" in {item["code"] for item in mutated["issues"]}


def test_n4_frozen_builder_refuses_forged_pass_over_oversize_live_measurement() -> None:
    results = [
        {
            "effective_runtime_config": {
                "prompt_size_estimate": {
                    "frame_without_slice_chars": 1000,
                    "frame_with_slice_chars": 6200,
                    "slice_added_chars": 5200,
                    "frame_without_slice_estimated_tokens": 250,
                    "frame_with_slice_estimated_tokens": 1550,
                    "slice_added_estimated_tokens": 1300,
                }
            }
        }
    ]
    forged_gate = contract._prompt_size_gate(results)
    forged_gate["within_limit_by_index"] = [True]
    forged_gate["status"] = "pass"
    live = {
        "diagnostic_projection": contract._FROZEN_DIAGNOSTIC_PROJECTION,
        "generation_results": results,
        "prompt_size_gate": forged_gate,
    }

    with pytest.raises(RuntimeError, match="gy_n4_prompt_size_projection_invalid"):
        contract._build_frozen_artifact_payload(live)


def test_n4_frozen_builder_refuses_already_frozen_input_without_measurement() -> None:
    frozen = _alternate_honest_frozen_receipt_payload()

    with pytest.raises(RuntimeError, match="gy_n4_prompt_size_live_measurement_missing"):
        contract._build_frozen_artifact_payload(frozen)


def test_n4_frozen_builder_rejects_malformed_result_sibling() -> None:
    live = _live_payload_for_frozen(_alternate_honest_frozen_receipt_payload())
    live["generation_results"].append("malformed-sibling")

    with pytest.raises(RuntimeError, match="gy_n4_generation_result_denominator_invalid"):
        contract._build_frozen_artifact_payload(live)


def test_n4_rederive_rejects_live_semantic_receipt_drift(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    committed = _alternate_honest_frozen_receipt_payload()
    output_path = tmp_path / contract.OUTPUT_PATH
    output_path.parent.mkdir(parents=True)
    output_path.write_text(json.dumps(committed), encoding="utf-8")
    live = _live_payload_for_frozen(committed)
    live["generation_results"][0]["grounding_dispositions"][0]["selected_relation"] = (
        "certified-specialization"
    )
    live["behavioral_mutations"] = []
    monkeypatch.setattr(contract, "build_live_payload", lambda _repo_root: live)
    monkeypatch.setattr(
        contract,
        "validate_payload",
        lambda _payload: {"status": "pass", "issues": [], "outputs": []},
    )

    report = contract.validate_rederive_audit(tmp_path)

    assert "frozen_payoff_live_receipt_drift" in {item["code"] for item in report["issues"]}


def test_n4_rederive_rejects_live_artifact_drift_outside_receipt_projection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    committed = _alternate_honest_frozen_receipt_payload()
    output_path = tmp_path / contract.OUTPUT_PATH
    output_path.parent.mkdir(parents=True)
    output_path.write_text(json.dumps(committed), encoding="utf-8")
    live = _live_payload_for_frozen(committed)
    live["producer"] = "tampered_producer_outside_receipt_projection"
    live["behavioral_mutations"] = []
    monkeypatch.setattr(contract, "build_live_payload", lambda _repo_root: live)
    monkeypatch.setattr(
        contract,
        "validate_payload",
        lambda _payload: {"status": "pass", "issues": [], "outputs": []},
    )

    report = contract.validate_rederive_audit(tmp_path)

    assert "frozen_artifact_live_drift" in {item["code"] for item in report["issues"]}


def test_n4_rederive_rejects_python_equality_alias_outside_receipt_projection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    committed = _alternate_honest_frozen_receipt_payload()
    committed["exact_json_type_probe"] = True
    output_path = tmp_path / contract.OUTPUT_PATH
    output_path.parent.mkdir(parents=True)
    output_path.write_text(json.dumps(committed), encoding="utf-8")
    live = _live_payload_for_frozen(_alternate_honest_frozen_receipt_payload())
    live["exact_json_type_probe"] = 1
    live["behavioral_mutations"] = []
    monkeypatch.setattr(contract, "build_live_payload", lambda _repo_root: live)
    monkeypatch.setattr(
        contract,
        "validate_payload",
        lambda _payload: {"status": "pass", "issues": [], "outputs": []},
    )

    report = contract.validate_rederive_audit(tmp_path)

    assert "frozen_artifact_live_drift" in {item["code"] for item in report["issues"]}


def test_n4_rederive_accepts_matching_semantic_receipt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    committed = _alternate_honest_frozen_receipt_payload()
    output_path = tmp_path / contract.OUTPUT_PATH
    output_path.parent.mkdir(parents=True)
    output_path.write_text(json.dumps(committed), encoding="utf-8")
    live = _live_payload_for_frozen(committed)
    live["behavioral_mutations"] = []
    monkeypatch.setattr(contract, "build_live_payload", lambda _repo_root: live)
    monkeypatch.setattr(
        contract,
        "validate_payload",
        lambda _payload: {"status": "pass", "issues": [], "outputs": []},
    )

    report = contract.validate_rederive_audit(tmp_path)

    assert "frozen_payoff_live_receipt_drift" not in {item["code"] for item in report["issues"]}


def test_n4_rederive_rejects_decorative_committed_receipt_mode(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    committed = _alternate_honest_frozen_receipt_payload()
    committed["frozen_payoff_receipt"]["mode"] = "decorative"
    output_path = tmp_path / contract.OUTPUT_PATH
    output_path.parent.mkdir(parents=True)
    output_path.write_text(json.dumps(committed), encoding="utf-8")
    live = _live_payload_for_frozen(_alternate_honest_frozen_receipt_payload())
    live["behavioral_mutations"] = []
    monkeypatch.setattr(contract, "build_live_payload", lambda _repo_root: live)
    monkeypatch.setattr(
        contract,
        "validate_payload",
        lambda _payload: {"status": "pass", "issues": [], "outputs": []},
    )

    report = contract.validate_rederive_audit(tmp_path)

    assert "frozen_payoff_receipt_mode_drift" in {item["code"] for item in report["issues"]}


def test_n4_rederive_does_not_trust_repointed_committed_receipt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    frozen = _alternate_honest_frozen_receipt_payload()
    live = _live_payload_for_frozen(frozen)
    live["behavioral_mutations"] = []
    committed = copy.deepcopy(frozen)
    committed["generation_results"][0]["grounding_dispositions"][0]["selected_relation"] = (
        "certified-specialization"
    )
    output_path = tmp_path / contract.OUTPUT_PATH
    output_path.parent.mkdir(parents=True)
    output_path.write_text(json.dumps(committed), encoding="utf-8")
    monkeypatch.setattr(contract, "build_live_payload", lambda _repo_root: live)
    monkeypatch.setattr(
        contract,
        "validate_payload",
        lambda _payload: {"status": "pass", "issues": [], "outputs": []},
    )

    report = contract.validate_rederive_audit(tmp_path)

    assert "frozen_payoff_receipt_hash_drift" in {item["code"] for item in report["issues"]}


def test_recorded_effective_config_source_flip_runs_behavior_and_restores_bytes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    runner = getattr(contract, "_run_recorded_config_source_flip", None)
    assert callable(runner), "recorded-config source-flip runner is missing"
    source_path = (
        tmp_path / "tools/quality/validation/check_layer3_gy_design_generation_contract.py"
    )
    source_path.parent.mkdir(parents=True)
    original = (
        b"def probe(expected):\n"
        b"    runtime_environment = _recorded_runtime_environment_values(expected)\n"
        b"    return runtime_environment\n"
    )
    source_path.write_bytes(original)

    def _completed(args: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        return subprocess.CompletedProcess(
            args=args,
            returncode=1,
            stdout="RuntimeError: recorded_effective_runtime_config_drift",
            stderr="",
        )

    monkeypatch.setattr(contract.subprocess, "run", _completed)

    result = runner(tmp_path)

    assert result["mutation_id"] == ("source_flip_recorded_effective_runtime_config_ignored")
    assert result["result"] == "RED"
    assert result["proof"]["drift_reason_observed"] is True
    assert source_path.read_bytes() == original


def test_prompt_size_source_flip_runs_behavior_and_restores_bytes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    runner = getattr(contract, "_run_prompt_size_source_flip", None)
    assert callable(runner), "prompt-size source-flip runner is missing"
    source_path = tmp_path / "src/polisyos/runtime/quality/design_generation.py"
    source_path.parent.mkdir(parents=True)
    original = (
        b"def _prompt_size_estimate(base_frame: object, sliced_frame: object) -> PromptSizeEstimate:\n"
        b"    base_chars = len(_json_for_prompt_size(base_frame))\n"
        b"    sliced_chars = len(_json_for_prompt_size(sliced_frame))\n"
        b"    added = max(0, sliced_chars - base_chars)\n"
        b"    return PromptSizeEstimate(\n"
        b"        frame_without_slice_chars=base_chars,\n"
        b"        frame_with_slice_chars=sliced_chars,\n"
        b"        slice_added_chars=added,\n"
        b"        frame_without_slice_estimated_tokens=_estimated_tokens(base_chars),\n"
        b"        frame_with_slice_estimated_tokens=_estimated_tokens(sliced_chars),\n"
        b"        slice_added_estimated_tokens=_estimated_tokens(added),\n"
        b"    )\n"
    )
    source_path.write_bytes(original)

    def _completed(args: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        return subprocess.CompletedProcess(
            args=args,
            returncode=1,
            stdout="AssertionError: prompt_size_measurement_not_actual_frames",
            stderr="",
        )

    monkeypatch.setattr(contract.subprocess, "run", _completed)

    result = runner(tmp_path)

    assert result["mutation_id"] == "source_flip_prompt_size_estimate_fixed_default"
    assert result["result"] == "RED"
    assert result["proof"]["drift_reason_observed"] is True
    assert source_path.read_bytes() == original


def test_candidate_lever_source_flip_runs_behavior_and_restores_bytes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    runner = getattr(contract, "_run_candidate_lever_source_flip", None)
    assert callable(runner), "candidate-lever source-flip runner is missing"
    source_path = tmp_path / "src/polisyos/scientist/agent/formalizer.py"
    source_path.parent.mkdir(parents=True)
    original = (
        b"    if executable_keys is not None:\n"
        b"        normalized = {\n"
        b"            key: value\n"
        b"            for key, value in normalized.items()\n"
        b"            if key in executable_keys or key in _CANDIDATE_ONLY_PARAM_KEYS\n"
        b"        }\n"
    )
    source_path.write_bytes(original)

    def _completed(args: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        return subprocess.CompletedProcess(
            args=args,
            returncode=1,
            stdout="KeyError: 'candidate_lever_id'",
            stderr="",
        )

    monkeypatch.setattr(contract.subprocess, "run", _completed)

    result = runner(tmp_path)

    assert result["mutation_id"] == "source_flip_candidate_lever_provenance_removed"
    assert result["result"] == "RED"
    assert result["proof"]["candidate_lever_loss_observed"] is True
    assert source_path.read_bytes() == original


def test_n4_source_flip_denominator_includes_recorded_effective_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_config_id = "source_flip_recorded_effective_runtime_config_ignored"

    def red(mutation_id: str) -> dict[str, str]:
        return {"mutation_id": mutation_id, "result": "RED"}

    monkeypatch.setattr(
        contract,
        "_run_formalizer_source_flip",
        lambda _repo_root: (red(contract.SOURCE_FLIP_MUTATION_ID),),
    )
    monkeypatch.setattr(
        contract,
        "_run_drafter_parser_source_flip",
        lambda _repo_root: red(contract.DRAFTER_PARSER_SOURCE_FLIP_MUTATION_ID),
    )
    monkeypatch.setattr(
        contract,
        "_run_recorded_config_source_flip",
        lambda _repo_root: red(recorded_config_id),
        raising=False,
    )
    monkeypatch.setattr(
        contract,
        "_run_prompt_size_source_flip",
        lambda _repo_root: red(contract.PROMPT_SIZE_SOURCE_FLIP_MUTATION_ID),
        raising=False,
    )
    monkeypatch.setattr(
        contract,
        "_run_candidate_lever_source_flip",
        lambda _repo_root: red(contract.CANDIDATE_LEVER_SOURCE_FLIP_MUTATION_ID),
        raising=False,
    )
    monkeypatch.setattr(
        contract,
        "_run_policy_verified_source_flip",
        lambda _repo_root: red(contract.POLICY_VERIFIED_SOURCE_FLIP_MUTATION_ID),
    )
    monkeypatch.setattr(
        contract,
        "_run_nl_source_flip",
        lambda _repo_root: red(contract.NL_SOURCE_FLIP_MUTATION_ID),
    )
    monkeypatch.setattr(
        contract,
        "_run_s2_source_flip",
        lambda _repo_root: red(contract.S2_SOURCE_FLIP_MUTATION_ID),
    )

    results = contract.run_source_flip_mutations(REPO_ROOT)

    assert tuple(item["mutation_id"] for item in results) == (
        contract.SOURCE_FLIP_MUTATION_ID,
        contract.DRAFTER_PARSER_SOURCE_FLIP_MUTATION_ID,
        recorded_config_id,
        contract.PROMPT_SIZE_SOURCE_FLIP_MUTATION_ID,
        contract.CANDIDATE_LEVER_SOURCE_FLIP_MUTATION_ID,
        contract.POLICY_VERIFIED_SOURCE_FLIP_MUTATION_ID,
        contract.NL_SOURCE_FLIP_MUTATION_ID,
        contract.S2_SOURCE_FLIP_MUTATION_ID,
    )


def test_n4_rederive_exposes_typed_generation_terminal_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = {
        "behavioral_mutations": [],
        "generation_results": [
            {
                "status": "generation_unavailable",
                "degraded_artifacts": [
                    {"reason": "drafter_degraded_mock_fallback"},
                ],
            }
        ],
    }
    monkeypatch.setattr(contract, "build_live_payload", lambda _repo_root: live)
    monkeypatch.setattr(
        contract,
        "validate_payload",
        lambda _payload: {"status": "fail", "issues": [], "outputs": []},
    )

    report = contract.validate_rederive_audit(REPO_ROOT)

    assert report["generation_terminal_evidence"] == [
        {
            "index": 0,
            "status": "generation_unavailable",
            "degraded_reasons": ["drafter_degraded_mock_fallback"],
        }
    ]


def test_n4_payload_rejects_source_flip_denominator_drift() -> None:
    payload: dict[str, Any] = {}

    missing = contract.validate_payload(payload)
    payload["source_flip_mutation_harness"] = {
        "mode": "--source-flip-mutations",
        "mutation_ids": list(contract.N4_SOURCE_FLIP_MUTATION_IDS),
        "property": "patch_source_then_causal_red_then_restore_exact_bytes",
    }
    present = contract.validate_payload(payload)

    assert "source_flip_mutation_denominator_drift" in {
        issue["code"] for issue in missing["issues"]
    }
    assert "source_flip_mutation_denominator_drift" not in {
        issue["code"] for issue in present["issues"]
    }


def test_n4_source_flip_denominator_rejects_missing_parser_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def red(mutation_id: str) -> dict[str, str]:
        return {"mutation_id": mutation_id, "result": "RED"}

    monkeypatch.setattr(
        contract,
        "_run_formalizer_source_flip",
        lambda _repo_root: (red(contract.SOURCE_FLIP_MUTATION_ID),),
    )
    monkeypatch.setattr(
        contract,
        "_run_drafter_parser_source_flip",
        lambda _repo_root: red("source_flip_wrong_parser_mutation"),
    )
    monkeypatch.setattr(
        contract,
        "_run_recorded_config_source_flip",
        lambda _repo_root: red(contract.RECORDED_CONFIG_SOURCE_FLIP_MUTATION_ID),
    )
    monkeypatch.setattr(
        contract,
        "_run_prompt_size_source_flip",
        lambda _repo_root: red(contract.PROMPT_SIZE_SOURCE_FLIP_MUTATION_ID),
    )
    monkeypatch.setattr(
        contract,
        "_run_candidate_lever_source_flip",
        lambda _repo_root: red(contract.CANDIDATE_LEVER_SOURCE_FLIP_MUTATION_ID),
    )
    monkeypatch.setattr(
        contract,
        "_run_policy_verified_source_flip",
        lambda _repo_root: red(contract.POLICY_VERIFIED_SOURCE_FLIP_MUTATION_ID),
    )
    monkeypatch.setattr(
        contract,
        "_run_nl_source_flip",
        lambda _repo_root: red(contract.NL_SOURCE_FLIP_MUTATION_ID),
    )
    monkeypatch.setattr(
        contract,
        "_run_s2_source_flip",
        lambda _repo_root: red(contract.S2_SOURCE_FLIP_MUTATION_ID),
    )

    results = contract.run_source_flip_mutations(REPO_ROOT)

    assert results == (
        {
            "mutation_id": "source_flip_harness_denominator",
            "result": "HARNESS_ERROR",
            "proof": {
                "expected": list(contract.N4_SOURCE_FLIP_MUTATION_IDS),
                "observed": [
                    contract.SOURCE_FLIP_MUTATION_ID,
                    "source_flip_wrong_parser_mutation",
                    contract.RECORDED_CONFIG_SOURCE_FLIP_MUTATION_ID,
                    contract.PROMPT_SIZE_SOURCE_FLIP_MUTATION_ID,
                    contract.CANDIDATE_LEVER_SOURCE_FLIP_MUTATION_ID,
                    contract.POLICY_VERIFIED_SOURCE_FLIP_MUTATION_ID,
                    contract.NL_SOURCE_FLIP_MUTATION_ID,
                    contract.S2_SOURCE_FLIP_MUTATION_ID,
                ],
            },
        },
    )


@pytest.mark.asyncio
async def test_formalizer_records_unknown_extra_field_healing() -> None:
    payload = _bundle(
        [
            InterventionSpec(
                intervention_id="tax_relief_probe",
                kind="tax_subsidy",
                target=_selector(),
                schedule=ScheduleSpec(start_step=0, duration_steps=1),
                params={"rate": Decimal("0.08")},
            )
        ]
    ).model_dump(mode="json")
    payload["problem_frame"]["unknown_extra_for_probe"] = "strip-me"
    formalizer = LLMFormalizerAgent(
        StaticLLMClient(json.dumps(payload)),
        model_name=SUPPORTED_GENERATION_MODEL_IDS[1],
        enable_response_healing=True,
    )
    draft = DraftResult(
        draft_id="draft_schema_healing_probe",
        problem_frame_ref="problem_gy_n4_cgf",
        narrative="Probe",
        interventions=[{"kind": "tax_subsidy", "params": {"rate": "0.08"}}],
        rationale="Probe",
    )

    bundle = await formalizer.formalize(draft)

    assert bundle.problem_frame.problem_id == "problem_gy_n4_cgf"
    assert formalizer.schema_healing_events
    assert formalizer.schema_healing_events[0]["path"] == ("problem_frame.unknown_extra_for_probe")
    assert formalizer.schema_healing_events[0]["normalized"] == ("stripped_unknown_extra_field")


@pytest.mark.asyncio
async def test_formalizer_strict_mode_refuses_unknown_extra_field_healing() -> None:
    payload = _bundle(
        [
            InterventionSpec(
                intervention_id="strict_extra_probe",
                kind="tax_subsidy",
                target=_selector(),
                schedule=ScheduleSpec(start_step=0, duration_steps=1),
                params={"rate": Decimal("0.08")},
            )
        ]
    ).model_dump(mode="json")
    payload["problem_frame"]["unknown_extra_for_probe"] = "must-refuse"
    formalizer = LLMFormalizerAgent(
        StaticLLMClient(json.dumps(payload)),
        model_name=SUPPORTED_GENERATION_MODEL_IDS[1],
        enable_response_healing=True,
        schema_healing_mode="strict",
    )
    draft = DraftResult(
        draft_id="draft_strict_extra_probe",
        problem_frame_ref="problem_gy_n4_cgf",
        narrative="Probe",
        interventions=[{"kind": "tax_subsidy", "params": {"rate": "0.08"}}],
        rationale="Probe",
    )

    with pytest.raises(FormalizerSchemaValidationError) as exc_info:
        await formalizer.formalize(draft)

    error = exc_info.value
    assert error.failure["phase"] == "schema_healing"
    assert error.field_errors == [
        {
            "path": "problem_frame.unknown_extra_for_probe",
            "raw": "must-refuse",
            "normalized": "stripped_unknown_extra_field",
            "note": ("schema_healed:problem_frame.unknown_extra_for_probe:unknown_extra_stripped"),
        }
    ]


@pytest.mark.asyncio
async def test_formalizer_strict_mode_refuses_unrecognized_bound_alias() -> None:
    payload = _bundle([_intervention("strict_bound_probe")]).model_dump(mode="json")
    payload["problem_frame"]["hard_constraints"] = [
        {
            "constraint_id": "strict_bound_constraint",
            "constraint_type": "hard",
            "value": "bounded",
            "bound": "not_a_bound",
        }
    ]
    formalizer = LLMFormalizerAgent(
        StaticLLMClient(json.dumps(payload)),
        model_name=SUPPORTED_GENERATION_MODEL_IDS[1],
        enable_response_healing=True,
        schema_healing_mode="strict",
    )
    draft = DraftResult(
        draft_id="draft_strict_bound_probe",
        problem_frame_ref="problem_gy_n4_cgf",
        narrative="Probe",
        interventions=[{"kind": "tax_relief_rate", "params": {"rate": "0.08"}}],
        rationale="Probe",
    )

    with pytest.raises(FormalizerSchemaValidationError) as exc_info:
        await formalizer.formalize(draft)

    assert exc_info.value.failure["phase"] == "schema_healing"
    assert exc_info.value.field_errors[0]["path"] == ("problem_frame.hard_constraints.0.bound")


@pytest.mark.asyncio
@pytest.mark.parametrize("nullable_alias", ["description", "threshold", "scope"])
async def test_formalizer_strict_mode_refuses_null_constraint_alias(
    nullable_alias: str,
) -> None:
    payload = _bundle([_intervention("strict_null_alias_probe")]).model_dump(mode="json")
    payload["problem_frame"]["hard_constraints"] = [
        {
            "constraint_id": "strict_null_alias_constraint",
            "constraint_type": "hard",
            "value": "bounded",
            nullable_alias: None,
        }
    ]
    formalizer = LLMFormalizerAgent(
        StaticLLMClient(json.dumps(payload)),
        model_name=SUPPORTED_GENERATION_MODEL_IDS[1],
        enable_response_healing=True,
        schema_healing_mode="strict",
    )
    draft = DraftResult(
        draft_id="draft_strict_null_alias_probe",
        problem_frame_ref="problem_gy_n4_cgf",
        narrative="Probe",
        interventions=[{"kind": "tax_relief_rate", "params": {"rate": "0.08"}}],
        rationale="Probe",
    )

    with pytest.raises(FormalizerSchemaValidationError) as exc_info:
        await formalizer.formalize(draft)

    assert exc_info.value.failure["phase"] == "schema_healing"
    assert exc_info.value.field_errors[0]["path"].endswith(nullable_alias)


@pytest.mark.asyncio
async def test_formalizer_records_trinity_root_wrapper_healing() -> None:
    payload = {
        "schema_version": "1.0",
        "root": _bundle(
            [
                InterventionSpec(
                    intervention_id="tax_relief_probe",
                    kind="tax_subsidy",
                    target=_selector(),
                    schedule=ScheduleSpec(start_step=0, duration_steps=1),
                    params={"rate": Decimal("0.08")},
                )
            ]
        ).model_dump(mode="json"),
    }
    formalizer = LLMFormalizerAgent(
        StaticLLMClient(json.dumps(payload)),
        model_name=SUPPORTED_GENERATION_MODEL_IDS[1],
        enable_response_healing=True,
    )
    draft = DraftResult(
        draft_id="draft_root_wrapper_healing_probe",
        problem_frame_ref="problem_gy_n4_cgf",
        narrative="Probe",
        interventions=[{"kind": "tax_subsidy", "params": {"rate": "0.08"}}],
        rationale="Probe",
    )

    bundle = await formalizer.formalize(draft)

    assert bundle.policy_spec.interventions[0].intervention_id == "tax_relief_probe"
    assert any(
        item["path"] == "root" and item["normalized"] == "unwrapped_trinity_bundle_root"
        for item in formalizer.schema_healing_events
    )


@pytest.mark.asyncio
async def test_formalizer_live_path_rejects_ambiguous_root_wrapper() -> None:
    inner = _bundle([_intervention("inner_candidate")])
    outer = _bundle([_intervention("outer_candidate")]).model_dump(mode="json")
    outer["root"] = inner.model_dump(mode="json")
    formalizer = LLMFormalizerAgent(
        StaticLLMClient(json.dumps(outer)),
        model_name=SUPPORTED_GENERATION_MODEL_IDS[1],
        enable_response_healing=True,
    )
    draft = DraftResult(
        draft_id="draft_ambiguous_root_probe",
        problem_frame_ref="problem_gy_n4_cgf",
        narrative="Probe",
        interventions=[{"kind": "tax_relief_rate", "params": {"rate": "0.08"}}],
        rationale="Probe",
    )

    result = await formalizer.formalize(draft)

    intervention_ids = {item.intervention_id for item in result.policy_spec.interventions}
    assert intervention_ids.isdisjoint({"inner_candidate", "outer_candidate"})
    assert formalizer.schema_healing_events == ()


def test_formalizer_path_rejects_ambiguous_root_wrapper() -> None:
    inner = _bundle([_intervention("inner_candidate")])
    outer = _bundle([_intervention("outer_candidate")]).model_dump(mode="json")
    outer["root"] = inner.model_dump(mode="json")

    assert (
        trinity_bundle_formalizer_generator_path(
            inner,
            recorded_calls=(_formalizer_call(parsed_json=outer),),
        )
        == "path_unrecorded"
    )


def test_formalizer_path_rejects_root_schema_version_disagreement() -> None:
    inner = _bundle([_intervention("inner_candidate")])
    payload = {
        "schema_version": "9.9",
        "root": inner.model_dump(mode="json"),
    }

    assert (
        trinity_bundle_formalizer_generator_path(
            inner,
            recorded_calls=(_formalizer_call(parsed_json=payload),),
        )
        == "path_unrecorded"
    )


def test_formalizer_path_rejects_unregistered_double_underscore_alias() -> None:
    expected_payload = _bundle([_intervention("parameter_alias_probe")]).model_dump(mode="json")
    expected_payload["policy_spec"]["parameters"] = [
        {
            "param_id": "rate_parameter",
            "intervention_id": "parameter_alias_probe",
            "param_path": "rate",
            "default_value": "0.08",
        }
    ]
    expected = TrinityBundle.model_validate(expected_payload)
    recorded_payload = copy.deepcopy(expected_payload)
    parameter = recorded_payload["policy_spec"]["parameters"][0]
    parameter["param__id"] = parameter.pop("param_id")

    assert (
        trinity_bundle_formalizer_generator_path(
            expected,
            recorded_calls=(_formalizer_call(parsed_json=recorded_payload),),
        )
        == "path_unrecorded"
    )


def test_formalizer_path_accepts_registered_parameter_alias() -> None:
    expected_payload = _bundle([_intervention("registered_alias_probe")]).model_dump(mode="json")
    expected_payload["policy_spec"]["parameters"] = [
        {
            "param_id": "rate_parameter",
            "intervention_id": "registered_alias_probe",
            "param_path": "rate",
            "default_value": "0.08",
        }
    ]
    expected = TrinityBundle.model_validate(expected_payload)
    recorded_payload = copy.deepcopy(expected_payload)
    parameter = recorded_payload["policy_spec"]["parameters"][0]
    parameter["intervention__id"] = parameter.pop("intervention_id")

    assert (
        trinity_bundle_formalizer_generator_path(
            expected,
            recorded_calls=(_formalizer_call(parsed_json=recorded_payload),),
        )
        == "model_generated"
    )


def test_formalizer_path_rejects_conflicting_registered_alias() -> None:
    expected_payload = _bundle([_intervention("parameter_conflict_probe")]).model_dump(mode="json")
    expected_payload["policy_spec"]["parameters"] = [
        {
            "param_id": "rate_parameter",
            "intervention_id": "parameter_conflict_probe",
            "param_path": "rate",
            "default_value": "0.08",
        }
    ]
    expected = TrinityBundle.model_validate(expected_payload)
    recorded_payload = copy.deepcopy(expected_payload)
    recorded_payload["policy_spec"]["parameters"][0]["intervention__id"] = "different_intervention"

    assert (
        trinity_bundle_formalizer_generator_path(
            expected,
            recorded_calls=(_formalizer_call(parsed_json=recorded_payload),),
        )
        == "path_unrecorded"
    )


@pytest.mark.asyncio
async def test_formalizer_preserves_candidate_grounding_axis_params() -> None:
    payload = _bundle(
        [
            InterventionSpec(
                intervention_id="axis_preservation_probe",
                kind="tax_credit",
                target=_selector(),
                schedule=ScheduleSpec(start_step=0, duration_steps=1),
                params={
                    "rate": Decimal("0.08"),
                    "target_world_slot": "global.tax_rate",
                    "sign": "decrease",
                    "outcome_slots": ["government.balance"],
                    "effect_path": ["tax_credit_rate", "global.tax_rate", "government.balance"],
                    "estimand": "average_treatment_effect",
                },
            )
        ]
    ).model_dump(mode="json")
    formalizer = LLMFormalizerAgent(
        StaticLLMClient(json.dumps(payload)),
        model_name=SUPPORTED_GENERATION_MODEL_IDS[1],
        enable_response_healing=True,
    )
    draft = DraftResult(
        draft_id="draft_axis_preservation_probe",
        problem_frame_ref="problem_gy_n4_cgf",
        narrative="Probe",
        interventions=[{"kind": "tax_credit", "params": {"rate": "0.08"}}],
        rationale="Probe",
    )

    bundle = await formalizer.formalize(draft)
    intervention = bundle.policy_spec.interventions[0]
    assert intervention.kind == "tax_credit"
    params = intervention.params

    assert params["target_world_slot"] == "global.tax_rate"
    assert params["sign"] == "decrease"
    assert params["outcome_slots"] == ["government.balance"]
    assert params["effect_path"] == [
        "tax_credit_rate",
        "global.tax_rate",
        "government.balance",
    ]
    assert params["estimand"] == "average_treatment_effect"


def test_novel_candidate_with_false_analog_evidence_routes_to_cg3() -> None:
    """Exercise CG3 mechanics with a unit-* reference, not production K_ref."""
    problem = _test_design_problem()
    reference = _unit_credal_reference()
    intervention = InterventionSpec(
        intervention_id="household_transfer_tax_credit_like_probe",
        kind="household_transfer",
        target=_selector(),
        schedule=ScheduleSpec(start_step=0, duration_steps=1),
        params={"rate": Decimal("0.08")},
        notes=[
            "Household tax credit-like transfer near fiscal relief text.",
        ],
    )

    candidates, dispositions = dg._content_bound_candidates(
        design_problem=problem,
        design_problem_ref="sha256:" + "d" * 64,
        bundle=_bundle([intervention]),
        model_id=SUPPORTED_GENERATION_MODEL_IDS[1],
        draft_path="model_generated",
        formalizer_path="model_generated",
        critic_path="model_generated",
        critique_verdict="unit_probe",
        calls=(_llm_call(),),
        repo_root=REPO_ROOT,
        world_model_record_ref=_WORLD_MODEL_RECORD_REF,
        reference=reference,
    )

    assert candidates == ()
    [disposition] = dispositions
    assert disposition.selected_relation == "novel-candidate"
    assert disposition.disposition == "novel_cg3"
    assert disposition.cg3_decision is not None
    assert disposition.rejected_cause is not None
    assert disposition.rejected_cause["cg1_relation"] == "novel-candidate"
    assert "target" in disposition.rejected_cause["cg1_critical_contradictions"]


def _scenario_input(recording: dict[str, Any]) -> dict[str, Any]:
    """Issue a new candidate-only scenario with explicit targets and draft amounts.

    The two captures are independently replayed as negative controls. Use their
    draft parameters as the inputs of a new, all-participants experiment. The
    first capture needs a new formalizer exchange; the second preserves its
    complete retry sequence. No historical acceptance or spend is inferred.
    """
    from polisyos.common.serialization import extract_llm_json_object
    from tests._helpers.controlled_candidate_profile import _replace_controlled_formalizer_payload

    contract._validate_recording_fixture(recording)
    child = copy.deepcopy(recording)
    rows = child["responses"]
    (draft_row,) = (row for row in rows if row["role"] == "draft")
    draft = extract_llm_json_object(draft_row["raw_response"])
    successful = [row for row in rows if row["role"] == "formalizer" and row["status"] == "success"]
    final = successful[-1]
    bundle = extract_llm_json_object(final["raw_response"])
    assert len(draft["interventions"]) == len(bundle["policy_spec"]["interventions"]) == 3
    draft.update(
        draft_id="synthetic_all_participants",
        narrative="Test the declared candidate parameters on all participants.",
        rationale="New population. No claim about historical eligibility.",
        alternatives_considered=[],
    )
    for proposed, action in zip(
        draft["interventions"], bundle["policy_spec"]["interventions"], strict=True
    ):
        assert proposed["mechanism_type"] == action["kind"]
        proposed.pop("target_population")
        proposed["target"] = _selector().model_dump(mode="json")
        proposed["description"] = "Synthetic all-participants experiment."
        proposed.pop("rationale", None)
        action["params"] = json.loads(json.dumps(proposed["parameters"]), parse_float=str)
        action["target"] = proposed["target"]
    for row, payload in ((draft_row, draft), (final, bundle)):
        row["derived_from_response_hash"] = row["raw_response_hash"]
        _replace_controlled_formalizer_payload(row, payload)
    if recording["design_problem_id"] != _CANDIDATE_SCENARIO_RECORDING_ID:
        assert all(row["status"] == "success" for row in rows)
        # Challenge each actual stage with its own payload. A formalizer reply
        # must never impersonate an empty constraints review.
        (review,) = (row for row in rows if row["role"] == "drafter_multipass")
        (critic,) = (row for row in rows if row["role"] == "critic")
        review["derived_from_response_hash"] = review["raw_response_hash"]
        _replace_controlled_formalizer_payload(review, {"findings": [], "confidence_adjustment": 0})
        consolidation = copy.deepcopy(draft_row)
        consolidation["role"] = consolidation["role_hint"] = "drafter_consolidation"
        consolidation["derived_from_response_hash"] = draft_row["raw_response_hash"]
        _replace_controlled_formalizer_payload(
            consolidation,
            {
                key: draft[key]
                for key in ("narrative", "interventions", "rationale", "alternatives_considered")
            },
        )
        rows[:] = [draft_row, review, copy.deepcopy(review), consolidation, final, critic]
        for index, row in enumerate(rows):
            row["call_index"] = index
    # No historical critique applies to a changed target.
    from tests._helpers.controlled_candidate_profile import _declare_synthetic_scope_objection

    (scenario_critic,) = (row for row in rows if row["role"] == "critic")
    _declare_synthetic_scope_objection(scenario_critic)
    child["response"] = copy.deepcopy(draft_row)
    child["derived_from_recording_id"] = recording["recording_id"]
    child["derived_from_content_hash"] = recording["recording_content_hash"]
    child["recording_source"] = "synthetic_controlled_overlay_of_recorded_capture"
    child["fixture_id"] = child["recording_id"] = (
        "synthetic_" + contract.gy_content_hash(rows)[7:27]
    )
    child["recording_content_hash"] = contract.gy_content_hash(
        {key: value for key, value in child.items() if key != "recording_content_hash"}
    )
    contract._validate_recording_fixture(child)
    return child


class _ScenarioReplayClient:
    """Replay a controlled scenario and bind its fresh critic to the live request."""

    def __init__(
        self,
        recording: dict[str, Any],
        parent: dict[str, Any],
        *,
        expected_problem_frame_id: str,
        model_ids: list[str] | None,
    ) -> None:
        from polisyos.common.serialization import extract_llm_json_object

        rows = recording.get("responses")
        parent_rows = parent.get("responses")
        if not isinstance(rows, list) or not isinstance(parent_rows, list):
            raise ValueError("synthetic_scope_critic_response_set_missing")
        if (
            recording.get("recording_source") != "synthetic_controlled_overlay_of_recorded_capture"
            or recording.get("derived_from_recording_id") != parent.get("recording_id")
            or recording.get("derived_from_content_hash") != parent.get("recording_content_hash")
        ):
            raise ValueError("synthetic_scope_critic_parent_mismatch")
        critic_rows = (
            (index, row)
            for index, row in enumerate(rows)
            if isinstance(row, dict) and row.get("role") == "critic"
        )
        try:
            critic_index, critic_row = next(critic_rows)
        except StopIteration as exc:
            raise ValueError("synthetic_scope_critic_response_missing") from exc
        if next(critic_rows, None) is not None:
            raise ValueError("synthetic_scope_critic_response_not_unique")
        parent_critic_hashes = {
            row.get("raw_response_hash")
            for row in parent_rows
            if isinstance(row, dict)
            and row.get("role") == "critic"
            and row.get("status") == "success"
        }
        if (
            critic_row.get("status") != "success"
            or critic_row.get("derived_from_response_hash") not in parent_critic_hashes
            or critic_row.get("raw_response_hash") == critic_row.get("derived_from_response_hash")
        ):
            raise ValueError("synthetic_scope_critic_requires_fresh_overlay")
        report = extract_llm_json_object(str(critic_row.get("raw_response") or ""))
        if (
            report.get("report_id") != "synthetic_population_scope_review"
            or "ir_ref" in report
            or "problem_frame_ref" in report
        ):
            raise ValueError("synthetic_scope_critic_response_not_new_unbound_review")
        self._critic_call_index = critic_index
        self._expected_problem_frame_id = expected_problem_frame_id
        self._model_ids = None if model_ids is None else list(model_ids)
        self._replay = contract.RecordedGenerationReplayClient(recording)

    @property
    def _cursor(self) -> int:
        return self._replay._cursor

    async def list_model_ids(self, *, timeout: float | None = None) -> list[str]:
        if self._model_ids is not None:
            return list(self._model_ids)
        return await self._replay.list_model_ids(timeout=timeout)

    async def generate(self, **kwargs: Any) -> GatewayLLMResponse:
        from polisyos.common.serialization import extract_llm_json_object
        from tests._helpers.controlled_candidate_profile import (
            _bind_synthetic_scope_review_to_expected_frame,
        )

        replay_index = self._replay._cursor
        response = await self._replay.generate(**kwargs)
        if replay_index != self._critic_call_index:
            return response
        user_message = kwargs.get("user")
        if not isinstance(user_message, str):
            raise ValueError("synthetic_scope_critic_current_request_missing")
        report = extract_llm_json_object(response.content)
        content = _bind_synthetic_scope_review_to_expected_frame(
            report,
            user_message,
            expected_problem_frame_id=self._expected_problem_frame_id,
        )
        if not isinstance(response.raw, dict):
            raise ValueError("synthetic_scope_critic_raw_response_unavailable")
        raw = dict(response.raw)
        raw["content"] = content
        return replace(response, content=content, raw=raw)


def _scenario_replay_client(
    recording: dict[str, Any],
    *,
    expected_problem_frame_id: str | None = None,
    model_ids: list[str] | None = None,
) -> _ScenarioReplayClient:
    """Bind the synthetic critic only to the actual bundle and frame in its request."""
    parent = next(
        item
        for item in _recordings()
        if item.get("recording_id") == recording.get("derived_from_recording_id")
        and item.get("recording_content_hash") == recording.get("derived_from_content_hash")
    )
    expected_frame_id = expected_problem_frame_id
    if expected_frame_id is None:
        expected_frame_id = (
            contract._design_problem(recording).to_scientist_problem_frame().frame_id
        )
    return _ScenarioReplayClient(
        recording,
        parent,
        expected_problem_frame_id=expected_frame_id,
        model_ids=model_ids,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("index", "path", "calls"),
    [
        (0, "policy_spec.interventions[0].kind", 4),
        (1, "policy_spec.interventions[0].params.duration_months", 9),
    ],
)
async def test_source_draft_conflict_retains_history_and_stops_before_critic(
    index: int, path: str, calls: int
) -> None:
    """Never substitute a new successful scenario for the original incompatible trace."""
    recording = _recordings()[index]
    before = copy.deepcopy(recording)
    experiment = _scenario_input(recording)
    assert experiment["derived_from_content_hash"] == recording["recording_content_hash"]
    assert experiment["recording_content_hash"] != recording["recording_content_hash"]
    assert recording == before
    client = contract.RecordedGenerationReplayClient(recording)
    with contract._recorded_runtime_environment(recording):
        run = await dg.generate_design_candidate_proposal_under_a(
            contract._design_problem(recording),
            model_id=recording["model_id"],
            llm_client=client,
            repo_root=REPO_ROOT,
        )
    assert isinstance(run, dg.DesignGenerationOrganRun)
    assert run.draft is not None and run.trinity_bundle is None
    assert run.result.status == "generation_unavailable"
    assert run.result.candidates == ()
    assert client._cursor == len(run.result.llm_calls) == calls
    assert [(call.role_hint, call.status) for call in run.result.llm_calls] == [
        (row["role_hint"], row["status"]) for row in before["responses"][:calls]
    ]
    (failure,) = run.result.degraded_artifacts
    assert failure.organ == "formalizer"
    assert failure.reason == "formalizer_call_failed:FormalizerSchemaValidationError"
    assert failure.details["failure_phase"] == "draft_interventions"
    assert failure.details["field_errors"] == [{"path": path, "error": "draft_conflict"}]
    assert recording == before


@pytest.mark.asyncio
async def test_recorded_llm_organs_emit_diverse_cg3_dispositions_without_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise the controlled CG3 path with an explicit unit-* reference."""
    monkeypatch.setattr(
        dg, "build_credal_reference", _unit_credal_reference_for_candidate_generation
    )
    recording = _scenario_input(_recordings()[0])
    result = await generate_design_candidates_under_a(
        contract._design_problem(recording),
        model_id=str(recording["model_id"]),
        llm_client=_scenario_replay_client(recording),
        repo_root=REPO_ROOT,
    )

    assert result.status == "generated", [item.reason for item in result.degraded_artifacts]
    assert result.preflight.status == "supported"
    assert result.diversity_report.diverse_enough is True
    assert result.diversity_report.unique_diversity_key_count == 3
    assert len(result.grounding_dispositions) == 3
    assert result.grounding_disposition_summary.total_candidates == 3
    assert result.grounding_disposition_summary.novel_cg3 == 3
    assert result.candidates == ()
    assert result.surrogate_rankings == ()
    assert all(call.status == "success" for call in result.llm_calls)
    assert [call.role_hint for call in result.llm_calls] == [
        row["role"] for row in recording["responses"]
    ]
    assert {call.role_hint for call in result.llm_calls} >= {
        "draft",
        "formalizer",
        "critic",
    }
    proposal_ids = set()
    for disposition in result.grounding_dispositions:
        assert disposition.status == "candidate_unverified"
        assert disposition.disposition == "novel_cg3"
        assert disposition.cg3_decision == "acquire_then_decide"
        assert disposition.candidate_id is None
        assert disposition.shadow_atom_content_hash is None
        assert disposition.raw_candidate_hash.startswith("sha256:")
        proposal_ids.add(disposition.proposal_id)
    assert len(proposal_ids) == 3
    assert firewall_issues_for_result(result) == ()


def test_cg1_index_prewarm_builds_real_index_for_unit_reference() -> None:
    """Exercise real CG1 prewarm mechanics without claiming production K_ref."""
    from polisyos.runtime.quality.grounding_relation import GroundingRelationEngine
    from tests.unit.runtime.quality.test_grounding_relation import (
        _reference as grounding_relation_test_reference,
    )

    # The helper uses explicit unit-* component versions and content hashes.
    # This is a mechanism fixture, not a production-owner epoch or authority.
    reference = grounding_relation_test_reference()
    engine = GroundingRelationEngine(reference)

    elapsed = dg._prewarm_grounding_relation_index(
        engine,
        design_problem=_test_design_problem(),
    )

    assert elapsed >= 0.0
    assert engine._fts_index is not None
    assert engine._fts_index._con is not None
    indexed_edges = {
        (str(modality), str(edge_id))
        for modality, edge_id in engine._fts_index._con.execute(
            "SELECT modality, edge_id FROM cg0_reference_edges"
        ).fetchall()
    }
    expected_edges = {(edge.modality, edge.edge_id) for edge in reference.essential_edges.values()}
    assert len(expected_edges) == 13
    assert indexed_edges == expected_edges


@pytest.mark.asyncio
async def test_problem_variation_recordings_produce_different_candidate_sets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compare proposals before grounding filters them out of the bound set."""
    monkeypatch.setattr(
        dg, "build_credal_reference", _unit_credal_reference_for_candidate_generation
    )
    recordings = [_scenario_input(row) for row in _recordings()]
    first = await dg.generate_design_candidate_bundle_under_a(
        contract._design_problem(recordings[0]),
        model_id=str(recordings[0]["model_id"]),
        llm_client=_scenario_replay_client(recordings[0]),
        repo_root=REPO_ROOT,
    )
    second = await dg.generate_design_candidate_bundle_under_a(
        contract._design_problem(recordings[1]),
        model_id=str(recordings[1]["model_id"]),
        llm_client=_scenario_replay_client(recordings[1]),
        repo_root=REPO_ROOT,
    )

    for run in (first, second):
        assert run.result.status == "generated"
        assert run.trinity_bundle is not None
        assert len(run.result.grounding_dispositions) == 3
        assert run.result.candidates == ()
        assert firewall_issues_for_result(run.result) == ()
    assert first.trinity_bundle is not None and second.trinity_bundle is not None
    left = first.trinity_bundle.policy_spec.interventions
    right = second.trinity_bundle.policy_spec.interventions
    assert len(left) == len(right) == 3
    assert {action.kind for action in left}.isdisjoint(action.kind for action in right)
    assert str(left[1].params["total_facility_cap"]) == "500000000"
    assert right[0].params["duration_months"] == 6
    assert first.result.grounding_disposition_summary.novel_cg3 == 3
    assert second.result.grounding_disposition_summary.abstain_or_blocked == 3

    probe = contract._problem_variation_report(first.result, second.result, recordings=recordings)
    # These are separate captures of the same request. Changing only its ID
    # cannot establish that the generator adapts to a different problem.
    assert probe["status"] == "fail"
    assert not probe["comparable"] and not probe["problems_differ"]
    assert probe["candidate_sets_differ"] is True
    for case, actions in zip(probe["cases"], [left, right], strict=True):
        assert {entry["operator"] for entry in case["candidate_set"]} == {
            action.kind for action in actions
        }
    results = [first.result, second.result]
    assert contract._variation_matches_results(probe, results)
    # A synthetic positive control for the instrument alone. It confers no
    # claim about model performance or the historical responses.
    contrast = [
        recordings[0],
        {"design_problem_id": "unit_heat", "domain": "public_health_heat_risk"},
    ]
    right_problem = dg.gy_content_hash(
        contract._design_problem(contrast[1]).model_dump(mode="json")
    )
    changed = second.result.model_copy(update={"design_problem_ref": right_problem})
    positive = contract._problem_variation_report(first.result, changed, recordings=contrast)
    assert positive["status"] == "pass" and positive["problems_differ"]
    assert contract._variation_matches_results(positive, [first.result, changed])
    assert not contract._variation_matches_results(positive, results)
    identical = first.result.model_copy(
        update={
            "design_problem_ref": right_problem,
            "grounding_dispositions": tuple(reversed(first.result.grounding_dispositions)),
        }
    )
    same = contract._problem_variation_report(first.result, identical, recordings=contrast)
    assert same["comparable"] and not same["candidate_sets_differ"]
    assert same["status"] == "fail" and not same["authored_fixed_set_detected"]
    empty = changed.model_copy(
        update={
            "grounding_dispositions": (),
            "grounding_disposition_summary": dg.GroundingDispositionSummary(total_candidates=0),
        }
    )
    incomplete = contract._problem_variation_report(first.result, empty, recordings=contrast)
    assert incomplete["status"] == "fail" and not incomplete["comparable"]
    with pytest.raises(ValueError, match="problem_variation_source_denominator_mismatch"):
        contract._candidate_set(second.result.model_copy(update={"grounding_dispositions": ()}))
    with pytest.raises(ValueError, match="problem_variation_input_mismatch"):
        contract._problem_variation_report(second.result, first.result, recordings=recordings)
    for change in ("reorder", "omit", "replace", "not_run", "empty", "false_count"):
        altered = copy.deepcopy(probe)
        if change == "reorder":
            altered["cases"].reverse()
        elif change == "omit":
            altered["cases"].pop()
        elif change == "replace":
            altered["cases"][0]["candidate_set"] = altered["cases"][1]["candidate_set"]
        elif change == "not_run":
            altered["status"] = "not_run"
        elif change == "empty":
            altered["cases"][1]["candidate_set"] = []
        else:
            altered["cases"][0]["grounding_disposition_count"] = True
        assert not contract._variation_matches_results(altered, results)


@pytest.mark.asyncio
async def test_recorded_replay_serves_output_when_prompt_hash_drifts() -> None:
    recording = _recording_with_successful_first_response()
    recorded = recording["responses"][0]
    expected = recorded["raw_response"]
    recorded["prompt_hash"] = "sha256:" + "0" * 64
    if isinstance(recording.get("response"), dict):
        recording["response"]["prompt_hash"] = "sha256:" + "0" * 64

    result = await contract.RecordedGenerationReplayClient(recording).generate(
        system="current prompt text may drift",
        user="recorded output remains the replay contract",
        response_format={"type": "json_object"},
    )

    assert result.content == expected


@pytest.mark.asyncio
async def test_recorded_replay_rejects_raw_response_tamper() -> None:
    recording = _recording_with_successful_first_response()
    recording["responses"][0]["raw_response"] += "\n"
    client = contract.RecordedGenerationReplayClient(recording)

    with pytest.raises(RuntimeError, match="gy_n4_recorded_raw_response_hash_mismatch"):
        await client.generate(system="anything", user="anything")


@pytest.mark.asyncio
async def test_generation_cycle_revision_changes_lane0_prompt_hash_without_replay_gate() -> None:
    recording = _recordings()[1]
    base_problem = contract._design_problem(recording)
    revised_problem = base_problem.model_copy(
        update={
            "runtime_hints": {
                **base_problem.runtime_hints,
                "generation_cycle_grammar": (
                    "seed",
                    "repair:grounding_gap:major_claim_portfolio_refs_missing",
                ),
                "generation_cycle_revision": {
                    "source_counterexample_ref": (
                        "pdc://gy/n6/industrial_resilience_retooling/counterexample/001"
                    ),
                    "previous_candidate_ref": "candidate_09eb3877267a24e8",
                    "new_grammar_elements": (
                        "repair:grounding_gap:major_claim_portfolio_refs_missing",
                    ),
                },
            },
        }
    )

    base_client = CaptureDrafterPromptClient()
    revised_client = CaptureDrafterPromptClient()
    await LLMDrafterAgent(base_client).draft_policy(
        dg._with_generation_cycle_revision_context(
            base_problem.to_scientist_problem_frame(),
            design_problem=base_problem,
        )
    )
    await LLMDrafterAgent(revised_client).draft_policy(
        dg._with_generation_cycle_revision_context(
            revised_problem.to_scientist_problem_frame(),
            design_problem=revised_problem,
        )
    )

    base_call = base_client.calls[0]
    revised_call = revised_client.calls[0]
    base_hash = contract.gy_content_hash(
        {
            "system": base_call.get("system"),
            "user": base_call.get("user"),
            "response_format": base_call.get("response_format"),
        }
    )
    revised_hash = contract.gy_content_hash(
        {
            "system": revised_call.get("system"),
            "user": revised_call.get("user"),
            "response_format": revised_call.get("response_format"),
        }
    )

    assert base_hash != revised_hash
    assert "generation_cycle_revision" in revised_call["user"]
    assert "counterexample/001" in revised_call["user"]


@pytest.mark.asyncio
async def test_gateway_unavailable_returns_terminal_not_mock_candidate() -> None:
    recording = _recordings()[0]
    result = await generate_design_candidates_under_a(
        contract._design_problem(recording),
        model_id=str(recording["model_id"]),
        llm_client=GatewayUnavailableClient(),
        repo_root=REPO_ROOT,
    )

    assert result.status == "generation_unavailable"
    assert result.candidates == ()
    assert result.degraded_artifacts[0].generator_path == "degraded_mock_fallback"
    assert "models_endpoint_unavailable" in result.degraded_artifacts[0].reason


@pytest.mark.asyncio
async def test_proposal_only_n4_preserves_gateway_unavailable_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recording = _recordings()[0]
    model_id = str(recording["model_id"])
    monkeypatch.setattr(
        "polisyos.scientist.orchestration.llm.factory.create_traced_gateway_client",
        lambda **_kwargs: None,
    )

    result = await dg.generate_design_candidate_proposal_under_a(
        contract._design_problem(recording),
        model_id=model_id,
        repo_root=REPO_ROOT,
    )

    assert isinstance(result, dg.DesignGenerationOrganRun)
    assert result.result.status == "generation_unavailable"
    assert result.result.preflight.status == "gateway_unavailable"
    assert result.result.candidates == ()


@pytest.mark.asyncio
async def test_candidate_scenario_skips_unused_cg1_prewarm_but_grounded_lane_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Candidate N4 keeps its typed L2 limit; grounded N4 still requires CG1."""
    recording = _scenario_input(_recordings()[0])
    problem = contract._design_problem(recording)

    def _credal_reference_unavailable(*args: object, **kwargs: object) -> object:
        del args, kwargs
        raise ValueError("credal reference unavailable for control")

    monkeypatch.setattr(dg, "build_credal_reference", _credal_reference_unavailable)
    with contract._recorded_runtime_environment(recording) as recorded_config:
        assert recorded_config.cg1_index_prewarm_enabled is True

        candidate = await dg.generate_design_candidate_scenario_proposal_under_a(
            problem,
            model_id=str(recording["model_id"]),
            llm_client=_scenario_replay_client(recording),
            repo_root=REPO_ROOT,
        )

        assert isinstance(candidate, dg.N4CandidateScenarioProposalRun)
        assert candidate.k_ref_limitation_code == "candidate_scenario_l2_not_consumed"
        assert candidate.l2_confidence_vintage is None
        assert candidate.proposal.authority_purpose == "candidate_proposal"
        assert candidate.proposal.substrate_status == "unknown"
        assert candidate.proposal.n5_status == "not_run"
        assert candidate.proposal.n9_status == "not_run"
        assert candidate.proposal.s8_status == "not_run"

        grounded = await dg.generate_design_candidate_bundle_under_a(
            problem,
            model_id=str(recording["model_id"]),
            llm_client=_scenario_replay_client(recording),
            repo_root=REPO_ROOT,
        )

    assert isinstance(grounded, dg.DesignGenerationOrganRun)
    assert grounded.result.status == "generation_unavailable"
    assert grounded.result.degraded_artifacts[0].reason == (
        "cg1_index_prewarm_reference_unavailable"
    )
    assert grounded.result.candidates == ()
    assert grounded.result.effective_runtime_config is not None
    assert grounded.result.effective_runtime_config.cg1_index_prewarm_wall_seconds is None


@pytest.mark.asyncio
async def test_lane0_candidate_scenario_does_not_claim_registered_l2_vintage() -> None:
    """A lane0 fixture cannot be relabeled as the registered production vintage."""

    recording = _scenario_input(_recordings()[0])
    problem = contract._design_problem(recording)
    from tests.unit.runtime.quality.test_generation_cycle import (
        _cyc01_owner_bound_n5_case,
    )

    problem, context, _candidate = _cyc01_owner_bound_n5_case(problem_seed=problem)
    with contract._recorded_runtime_environment(recording):
        result = await dg.generate_design_candidate_scenario_proposal_under_a(
            problem,
            model_id=str(recording["model_id"]),
            llm_client=_scenario_replay_client(recording),
            repo_root=REPO_ROOT,
            cycle_substrate_context=context,
        )

    assert isinstance(result, dg.N4CandidateScenarioProposalRun)
    assert result.k_ref_limitation_code == "full_credal_reference_not_established"
    assert result.l2_confidence_vintage is None
    assert result.proposal.authority_purpose == "candidate_proposal"
    assert result.proposal.substrate_status == "unknown"
    assert result.proposal.n5_status == "not_run"
    assert result.proposal.n9_status == "not_run"
    assert result.proposal.s8_status == "not_run"


_CANDIDATE_SCENARIO_RECORDING_ID = "gy_n4_cgf_decisive_capture_1_20260704_092222_049411"


def _candidate_scenario_recording() -> dict[str, Any]:
    """Select the complete role-aligned recorded candidate-scenario trace."""
    return next(
        copy.deepcopy(item)
        for item in _recordings()
        if item.get("design_problem_id") == _CANDIDATE_SCENARIO_RECORDING_ID
    )


async def _record_candidate_scenario_proposal(
    problem: DesignProblem,
    context: CycleSubstrateContext,
    recording: dict[str, Any],
) -> dg.N4CandidateProposalSource:
    """Produce one actual candidate-only N4 source from the checked recording."""
    replay = _scenario_replay_client(
        recording,
        expected_problem_frame_id=problem.to_scientist_problem_frame().frame_id,
    )
    with contract._recorded_runtime_environment(recording):
        result = await dg.generate_design_candidate_scenario_proposal_under_a(
            problem,
            model_id=str(recording["model_id"]),
            llm_client=replay,
            repo_root=REPO_ROOT,
            cycle_substrate_context=context,
        )
    assert type(result) is dg.N4CandidateScenarioProposalRun
    responses = recording["responses"]
    assert isinstance(responses, list)
    assert all(isinstance(response, dict) for response in responses)
    assert replay._cursor == len(result.proposal.llm_calls) == len(responses)
    assert tuple(
        (call.call_index, call.role_hint, call.status) for call in result.proposal.llm_calls
    ) == tuple(
        (response["call_index"], response["role_hint"], response["status"])
        for response in responses
    )
    assert {call.role_hint for call in result.proposal.llm_calls} >= {
        "draft",
        "formalizer",
        "critic",
    }
    return result.proposal


@pytest.mark.asyncio
async def test_existing_candidate_scenario_grounding_refuses_missing_credal_reference(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing owner K_ref stops before the actual CGF emits any disposition."""
    recording = _scenario_input(_candidate_scenario_recording())
    problem = contract._design_problem(recording)
    from tests.unit.runtime.quality.test_generation_cycle import (
        _cyc01_owner_bound_n5_case,
    )

    problem, context, _candidate = _cyc01_owner_bound_n5_case(problem_seed=problem)
    proposal = await _record_candidate_scenario_proposal(problem, context, recording)
    source_llm_calls = proposal.llm_calls
    assert proposal.authority_purpose == "candidate_proposal"
    assert proposal.n5_status == "not_run"
    assert proposal.n8_status == "not_run"
    assert len(proposal.llm_calls) == 10

    cgf_calls: list[dict[str, Any]] = []

    def record_cgf_call(**kwargs: Any) -> Any:
        cgf_calls.append(kwargs)
        raise AssertionError("CGF must not run without an owner-resolved K_ref")

    monkeypatch.setattr(dg, "_content_bound_candidates", record_cgf_call)
    with pytest.raises(DesignGenerationError) as captured:
        dg.ground_existing_candidate_scenario_proposal(
            proposal,
            problem=problem,
            context=context,
            repo_root=tmp_path,
        )

    assert captured.value.code == "candidate_scenario_credal_reference_unavailable"
    assert cgf_calls == []
    assert proposal.llm_calls == source_llm_calls


@pytest.mark.asyncio
async def test_existing_candidate_scenario_grounding_rejects_foreign_problem_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rehashed proposal from another problem cannot enter the CGF lane."""
    from polisyos.pdc import gy_content_hash

    recording = _scenario_input(_candidate_scenario_recording())
    problem = contract._design_problem(recording)
    from tests.unit.runtime.quality.test_generation_cycle import (
        _cyc01_owner_bound_n5_case,
    )

    problem, context, _candidate = _cyc01_owner_bound_n5_case(problem_seed=problem)
    proposal = await _record_candidate_scenario_proposal(problem, context, recording)
    assert len(proposal.llm_calls) == 10
    foreign_problem = problem.model_copy(
        update={"design_problem_id": f"{problem.design_problem_id}_foreign"}
    )
    foreign_problem_ref = gy_content_hash(foreign_problem.model_dump(mode="json"))
    foreign_source = dg.N4CandidateProposalSource.model_validate(
        {
            **proposal.model_dump(mode="python"),
            "design_problem_ref": foreign_problem_ref,
        }
    )

    def reject_reference_build(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise AssertionError("problem/source binding must be checked before K_ref")

    def reject_cgf(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise AssertionError("problem/source binding must be checked before CGF")

    monkeypatch.setattr(dg, "build_credal_reference", reject_reference_build)
    monkeypatch.setattr(dg, "_content_bound_candidates", reject_cgf)
    with pytest.raises(DesignGenerationError) as captured:
        dg.ground_existing_candidate_scenario_proposal(
            foreign_source,
            problem=problem,
            context=context,
            repo_root=REPO_ROOT,
        )

    assert captured.value.code == "candidate_scenario_cgf_problem_binding_mismatch"


@pytest.mark.asyncio
async def test_existing_candidate_scenario_grounds_against_configured_owner_wmr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ground an existing N4 source against its configured WMR and owner K_ref."""
    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.credal_reference import credal_reference_l2_source_profile
    from polisyos.runtime.quality.substrate_registry import catalog_serving_source_scope
    from tests._helpers.controlled_candidate_profile import (
        _compact_configured_procurement_fixture,
        _controlled_procurement_recording,
        _current_compiler_problem,
    )

    original_recording = _candidate_scenario_recording()
    original_problem = _current_compiler_problem(original_recording)
    recording = _controlled_procurement_recording(
        original_recording,
        outcome_variable=original_problem.outcome_of_interest.target_variable,
        new_scope_review=True,
    )
    problem = _current_compiler_problem(recording)
    tenant_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    cell_id = "existing-candidate-scenario-cgf"
    store = FileSystemCAS(
        tmp_path / "cas",
        tenant_id=tenant_id,
        cell_id=cell_id,
        ownership_enforced=True,
    )
    fixture = _compact_configured_procurement_fixture(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        recorded_problem=problem,
        artifact_store=store,
        tenant_id=tenant_id,
        cell_id=cell_id,
        include_synthetic_legal_reference=True,
    )
    selected_skg = fixture.selected_skg
    inputs = fixture.profile.context_inputs
    world_model_record = inputs.world_model_record
    assert world_model_record.skg_causal_prior_ref.skg_snapshot_ref == selected_skg.snapshot_ref
    assert world_model_record.skg_causal_prior_ref.skg_version_id == str(selected_skg.version_id)
    context = build_cycle_substrate_context(
        design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
        domain=problem.domain,
        substrate_registry=inputs.substrate_registry,
        selected_registry_entry_hashes=inputs.selected_registry_entry_hashes,
        world_model_record=world_model_record,
        intervention_substrate=inputs.intervention_substrate,
        candidate_levers=inputs.candidate_levers,
        transport_context=inputs.transport_context,
        source_pack_content_hash=inputs.source_pack_content_hash,
        substrate_input_content_hash=inputs.substrate_input_content_hash,
    )
    proposal = await _record_candidate_scenario_proposal(problem, context, recording)
    actual_cgf = dg._content_bound_candidates
    cgf_inputs: list[dict[str, Any]] = []

    def run_actual_cgf(**kwargs: Any) -> Any:
        cgf_inputs.append(kwargs)
        return actual_cgf(**kwargs)

    def reject_second_n4_generation(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise AssertionError("existing-proposal grounding must not regenerate N4")

    monkeypatch.setattr(dg, "_content_bound_candidates", run_actual_cgf)
    monkeypatch.setattr(dg, "_run_design_generation_under_a", reject_second_n4_generation)
    assert fixture.actual_kref_roots == []
    with catalog_serving_source_scope(fixture.catalog_source):
        run = dg.ground_existing_candidate_scenario_proposal(
            proposal,
            problem=problem,
            context=context,
            repo_root=fixture.source_root,
        )
    assert fixture.actual_kref_roots == [str(fixture.source_root)]
    fixture.assert_l6_reader()
    assert fixture.l6_reads
    assert all(read["bundle"] == fixture.l6_witness for read in fixture.l6_reads)
    assert type(run) is dg.DesignGenerationOrganRun
    reference = run.credal_reference
    assert type(reference) is CredalReference
    assert reference.reference_hash.startswith("sha256:")
    assert reference.component_versions["WMR"] == world_model_record.content_hash
    assert {"L2", "L3", "L6", "WMR"}.issubset(reference.component_versions)
    assert [
        edge.modality
        for edge in reference.essential_edges.values()
        if edge.modality.startswith("L3_")
    ] == ["L3_REFERENCE_EDGE"]
    selected_l2_profile = credal_reference_l2_source_profile(reference)
    assert selected_l2_profile is not None
    assert selected_l2_profile.skg_causal_prior_ref == world_model_record.skg_causal_prior_ref
    assert selected_l2_profile.source_snapshot_ref == selected_skg.snapshot_ref
    assert selected_l2_profile.source_snapshot_sha256 == selected_skg.sha256
    assert run.cycle_substrate_context == context
    assert run.trinity_bundle == proposal.trinity_bundle
    assert run.draft == proposal.draft
    assert run.critique == proposal.critique
    assert run.result.design_problem_ref == proposal.design_problem_ref
    assert run.result.llm_calls == proposal.llm_calls
    assert len(run.result.llm_calls) == len(proposal.llm_calls) == len(recording["responses"])
    assert len(cgf_inputs) == 1
    assert cgf_inputs[0]["bundle"] == proposal.trinity_bundle
    assert cgf_inputs[0]["calls"] == proposal.llm_calls
    assert cgf_inputs[0]["cycle_substrate_context"] == context
    assert cgf_inputs[0]["reference"] is reference
    assert cgf_inputs[0]["reference"].reference_hash == reference.reference_hash
    assert run.result.grounding_disposition_summary.total_candidates == len(
        proposal.trinity_bundle.policy_spec.interventions
    )
    assert run.result.grounding_dispositions
    assert run.candidate_sources
    proposal_intervention_ids = {
        intervention.intervention_id
        for intervention in proposal.trinity_bundle.policy_spec.interventions
    }
    source_intervention_ids = {source.intervention_id for source in run.candidate_sources}
    assert {source.candidate_id for source in run.candidate_sources} == {
        candidate.candidate_id for candidate in run.result.candidates
    }
    assert source_intervention_ids <= proposal_intervention_ids
    assert all(
        source.grounding_relation_certificate.reference_versions == reference.component_versions
        for source in run.candidate_sources
    )
    assert all(
        source.grounding_relation_certificate.selected_relation
        in {"exact", "certified-specialization"}
        for source in run.candidate_sources
    )


@pytest.mark.asyncio
async def test_selected_candidate_context_avoids_unused_reference_but_grounded_lane_requires_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reuse a typed selected candidate prompt without claiming CG1 authority."""
    recording = _scenario_input(_recordings()[0])
    problem, context = _historical_education_prompt_context()
    selected_slice = dg.derive_lever_space_prompt_slice(
        problem, repo_root=REPO_ROOT, cycle_substrate_context=context
    )
    assert selected_slice.status == "derived"
    assert selected_slice.entries
    assert {entry.binding_status for entry in selected_slice.entries} == {"candidate_unbound"}
    reference_calls: list[object] = []

    def unavailable_global_reference(*args: object, **kwargs: object) -> object:
        reference_calls.append(kwargs.get("world_model_record"))
        raise ValueError("global reference unavailable for the distinguishing control")

    monkeypatch.setattr(dg, "build_credal_reference", unavailable_global_reference)
    with contract._recorded_runtime_environment(recording):
        candidate = await dg.generate_design_candidate_scenario_proposal_under_a(
            problem,
            model_id=str(recording["model_id"]),
            llm_client=_scenario_replay_client(
                recording,
                expected_problem_frame_id=problem.to_scientist_problem_frame().frame_id,
            ),
            repo_root=REPO_ROOT,
            cycle_substrate_context=context,
        )
    assert reference_calls == []
    assert isinstance(candidate, dg.N4CandidateScenarioProposalRun)
    assert candidate.k_ref_limitation_code == "full_credal_reference_not_consumed"
    assert candidate.l2_confidence_vintage is None
    assert candidate.proposal.authority_purpose == "candidate_proposal"
    assert candidate.proposal.substrate_status == "unknown"
    assert candidate.proposal.n5_status == "not_run"

    with contract._recorded_runtime_environment(recording):
        grounded = await dg.generate_design_candidate_bundle_under_a(
            problem,
            model_id=str(recording["model_id"]),
            llm_client=_scenario_replay_client(
                recording,
                expected_problem_frame_id=problem.to_scientist_problem_frame().frame_id,
            ),
            repo_root=REPO_ROOT,
            cycle_substrate_context=context,
        )
    assert len(reference_calls) == 1
    assert isinstance(grounded, dg.DesignGenerationOrganRun)
    assert grounded.result.status == "generation_unavailable"
    assert grounded.result.degraded_artifacts[0].reason == "cg1_index_prewarm_reference_unavailable"
    assert grounded.result.candidates == ()


@pytest.mark.parametrize("mode", ["--write", "--rederive-audit"])
def test_n4_cli_preserves_verified_confidence_refusal_without_overwriting(
    mode: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from polisyos.data_forge.read_api.academic import confidence_layer_vintage_for_snapshot_digest

    vintage = confidence_layer_vintage_for_snapshot_digest(
        "583233169ab729bbcf4c7189c60ff97ba98e3b5146aded44402c87eaccf3a967"
    )
    assert vintage is not None
    declaration = json.loads(json.dumps(vintage.to_payload()))
    target = tmp_path / contract.OUTPUT_PATH
    target.parent.mkdir(parents=True)
    target.write_bytes(b"prior output")

    def withheld(root: Path) -> None:
        assert root == tmp_path.resolve()
        cause = ValueError(json.dumps({"confidence_layer_vintage": declaration}))
        raise dg.DesignGenerationError("credal_reference_unavailable") from cause

    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(contract, "build_live_payload", withheld)
    args = [mode, "--repo-root", str(tmp_path), "--output-format", "json"]
    assert contract.main(args) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "fail"
    assert report["issues"] == [
        {"code": "credal_reference_unavailable", "confidence_layer_vintage": declaration}
    ]
    assert target.read_bytes() == b"prior output"
    declaration["binding_status"] = "consumer_asserted"
    with pytest.raises(dg.DesignGenerationError, match="credal_reference_unavailable"):
        contract.main(args)
    assert target.read_bytes() == b"prior output"


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["registered", "tampered", "unrelated", "mixed"])
async def test_second_domain_replay_keeps_grounding_stop_before_model_calls(
    source: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unavailable reference cannot turn into a recording-count failure."""
    from polisyos.data_forge.read_api.academic import confidence_layer_vintage_for_snapshot_digest

    digest = "583233169ab729bbcf4c7189c60ff97ba98e3b5146aded44402c87eaccf3a967"
    vintage = confidence_layer_vintage_for_snapshot_digest(digest)
    assert vintage is not None
    declaration = vintage.to_payload()
    cause: object = {"confidence_layer_vintage": declaration}
    if source == "tampered":
        declaration["measurement_basis"] = "consumer_asserted"
    elif source == "unrelated":
        cause = ["unavailable"]
    elif source == "mixed":
        cause = {"confidence_layer_vintage": declaration, "another_error": True}

    def withheld(*args: object, **kwargs: object) -> None:
        raise ValueError(json.dumps(cause))

    problem, context = _historical_education_prompt_context()
    assert isinstance(context, CycleSubstrateContext)
    monkeypatch.setattr(dg, "build_credal_reference", withheld)
    recording = copy.deepcopy(_recordings()[0])
    with contract._recorded_runtime_environment(recording) as config:
        assert config.cg1_index_prewarm_enabled
        run = await dg.generate_design_candidate_bundle_under_a(
            problem,
            cycle_substrate_context=context,
            model_id=str(recording["model_id"]),
            llm_client=contract.RecordedGenerationReplayClient(copy.deepcopy(recording)),
            repo_root=REPO_ROOT,
        )

    assert run.result.status == "generation_unavailable"
    assert not run.result.llm_calls and not run.result.candidates
    (blocker,) = run.result.degraded_artifacts
    assert blocker.reason == "cg1_index_prewarm_reference_unavailable"
    message = "education_n4_blocked_before_calls:" + blocker.reason
    if source == "registered":
        assert blocker.details == {
            "limitation_code": "historical_l2_confidence_withheld",
            "snapshot_sha256": digest,
        }
        message += ":historical_l2_confidence_withheld"
    else:
        assert blocker.details == {}
    journal = tmp_path / "missing.jsonl"
    with pytest.raises(ValueError) as refusal:
        second_domain_pack._n4_owner_capture_from_organ_run(
            run,
            problem=problem,
            cycle_substrate_context=context,
            journal_path=journal,
            recording_source="live_gateway_real_n4_owner_journal_first",
            capture_environment={},
        )
    assert str(refusal.value) == message
    assert not journal.exists()
    with pytest.raises(ValueError) as reassembly:
        second_domain_pack._assemble_n4_owner_capture(
            run,
            problem=problem,
            cycle_substrate_context=context,
            journal_receipt={},
            recording_source="live_gateway_real_n4_owner_journal_first",
            capture_environment={},
        )
    assert str(reassembly.value) == message


def test_recognized_confidence_vintage_round_trips_exact_owner_json() -> None:
    """JSON array decoding must retain the exact tuple-backed owner limitation."""

    from polisyos.data_forge.domains.academic.knowledge.skg_versioning import (
        ConfidenceLayerVintage,
    )

    owner_vintage = ConfidenceLayerVintage(
        snapshot_sha256=("583233169ab729bbcf4c7189c60ff97ba98e3b5146aded44402c87eaccf3a967")
    )
    error = ValueError(json.dumps({"confidence_layer_vintage": owner_vintage.to_payload()}))

    assert dg._recognized_confidence_layer_vintage(error) == owner_vintage

    tampered_payload = json.loads(str(error))
    tampered_payload["confidence_layer_vintage"]["measurement_basis"] = "consumer_asserted"
    assert dg._recognized_confidence_layer_vintage(ValueError(json.dumps(tampered_payload))) is None


@pytest.mark.asyncio
async def test_unsupported_model_profile_rejects_before_generation() -> None:
    recording = _recordings()[0]
    result = await generate_design_candidates_under_a(
        contract._design_problem(recording),
        model_id="gpt-5-mini",
        llm_client=RecordedClientWithCatalog(
            recording,
            model_ids=list(SUPPORTED_GENERATION_MODEL_IDS),
        ),
        repo_root=REPO_ROOT,
    )

    assert result.status == "preflight_rejected"
    assert result.preflight.status == "unsupported"
    assert result.candidates == ()


@pytest.mark.asyncio
async def test_generation_closes_factory_owned_gateway_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recording = _recordings()[0]
    client = ClosableCatalogClient(model_ids=list(SUPPORTED_GENERATION_MODEL_IDS))
    monkeypatch.setattr(
        "polisyos.scientist.orchestration.llm.factory.create_traced_gateway_client",
        lambda **_kwargs: client,
    )

    result = await dg.generate_design_candidate_bundle_under_a(
        contract._design_problem(recording),
        model_id="unsupported/factory-owned",
        repo_root=REPO_ROOT,
    )

    assert result.result.status == "preflight_rejected"
    assert client.closed is True


@pytest.mark.asyncio
async def test_generation_does_not_close_caller_owned_gateway_client() -> None:
    recording = _recordings()[0]
    client = ClosableCatalogClient(model_ids=list(SUPPORTED_GENERATION_MODEL_IDS))

    result = await dg.generate_design_candidate_bundle_under_a(
        contract._design_problem(recording),
        model_id="unsupported/caller-owned",
        llm_client=client,
        repo_root=REPO_ROOT,
    )

    assert result.result.status == "preflight_rejected"
    assert client.closed is False


@pytest.mark.asyncio
async def test_gateway_catalog_only_model_reaches_candidate_proposal_lane() -> None:
    """The recorded catalog accepts this ID for a candidate-only N4 proposal."""
    recording = _scenario_input(_recordings()[0])
    gateway_only = "Future/Only-Gateway"
    result = await dg.generate_design_candidate_proposal_under_a(
        contract._design_problem(recording),
        model_id=gateway_only,
        llm_client=RecordedClientWithCatalog(
            recording,
            model_ids=[gateway_only],
            replay_client=_scenario_replay_client(recording),
        ),
        repo_root=REPO_ROOT,
    )

    assert isinstance(result, dg.N4CandidateProposalSource)
    assert result.authority_purpose == "candidate_proposal"
    assert result.status == "candidate_limited"
    assert result.preflight.status == "supported"
    assert gateway_only in result.preflight.live_model_ids
    assert result.model_id == gateway_only
    assert result.n5_status == "not_run"
    assert result.n8_status == "not_run"
    assert result.n9_status == "not_run"
    assert result.s8_status == "not_run"


@pytest.mark.asyncio
async def test_unknown_substrate_candidate_proposal_stops_before_atom_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real three-organ N4 path may persist a proposal without inventing N2 binding."""
    recording = _scenario_input(_recording_with_successful_first_response())
    model_id = str(recording["model_id"])
    problem = contract._design_problem(recording)

    def reject_atom_binding(**_kwargs: Any) -> Any:
        raise AssertionError("proposal-only N4 must stop before candidate atom binding")

    monkeypatch.setattr(dg, "_content_bound_candidates", reject_atom_binding)
    produce = dg.generate_design_candidate_proposal_under_a
    proposal = await produce(
        problem,
        model_id=model_id,
        llm_client=RecordedClientWithCatalog(
            recording,
            model_ids=[model_id],
            replay_client=_scenario_replay_client(recording),
        ),
        repo_root=REPO_ROOT,
    )

    assert proposal.design_problem_ref == contract.gy_content_hash(problem.model_dump(mode="json"))
    assert proposal.execution_band == "candidate"
    assert proposal.substrate_status == "unknown"
    assert proposal.limitation_code == "cycle_substrate_context_unavailable"
    assert proposal.n5_status == proposal.n8_status == "not_run"
    assert proposal.n9_status == proposal.s8_status == "not_run"
    assert proposal.draft.narrative
    assert proposal.trinity_bundle.policy_spec.interventions
    assert proposal.critique.verdict == "NEEDS_REVISION"
    assert any(issue.issue_id == "unverified_eligibility" for issue in proposal.critique.issues)
    assert (
        proposal.drafter_path
        == proposal.formalizer_path
        == proposal.critic_path
        == ("model_generated")
    )
    assert len(proposal.llm_calls) >= 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bad_role", "reason"),
    [
        ("draft", "drafter_degraded_mock_fallback"),
        ("formalizer", "formalizer_path_unrecorded"),
        ("critic", "critic_degraded_mock_fallback"),
    ],
)
async def test_degraded_organs_are_labeled_and_excluded(
    bad_role: str, reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        dg, "build_credal_reference", _unit_credal_reference_for_candidate_generation
    )
    monkeypatch.setenv("POLISYOS_N4_TERMINAL_SALVAGE_BACKOFF_BASE_S", "0")
    recording = _scenario_input(_recordings()[0])
    result = await generate_design_candidates_under_a(
        contract._design_problem(recording),
        model_id=str(recording["model_id"]),
        llm_client=BadOrganReplayClient(
            recording,
            bad_role=bad_role,
            replay_client=_scenario_replay_client(recording),
        ),
        repo_root=REPO_ROOT,
    )

    assert result.preflight.status == "supported"
    assert result.degraded_artifacts[0].organ == ("drafter" if bad_role == "draft" else bad_role)
    assert result.status == "generation_unavailable"
    assert result.candidates == ()
    assert result.degraded_artifacts[0].generator_path == "degraded_mock_fallback"
    assert result.degraded_artifacts[0].reason == reason


def test_unit_credal_reference_factory_rejects_selected_wmr() -> None:
    """The unit-* fixture must not stand in for an explicitly selected WMR."""
    with pytest.raises(
        AssertionError,
        match=r"unit-\* reference cannot stand in for a selected WMR binding",
    ):
        _unit_credal_reference_for_candidate_generation(REPO_ROOT, world_model_record=object())


def test_resolved_owner_atom_fake_surrogate_mechanics_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A valid owner-resolved atom reaches the surrogate resolver's typed refusal."""
    from types import SimpleNamespace

    from polisyos.runtime.quality import intervention_substrate as owner
    from polisyos.runtime.quality.intervention_atom_binding import (
        intervention_atom_content_hash,
    )
    from polisyos.runtime.quality.world_model_record import ResolvedWorldModelAtomBinding

    bundle = owner.load_l6_intervention_substrate(REPO_ROOT)
    atom, binding = owner._resolve_owner_atom_world_binding(
        bundle=bundle,
        operator_kind="budget_allocation_multiplier",
        raw_knob=bundle.knob_dictionary["budget_allocation_multiplier"],
        parameter_value=1.25,
    )
    assert isinstance(binding, ResolvedWorldModelAtomBinding)
    assert binding.world_model_record_id == atom.world_model_record_ref
    assert tuple(slot.slot_id for slot in binding.target_slot_bindings) == atom.target_world_slots
    assert intervention_atom_content_hash(atom) == atom.content_hash
    candidate = SimpleNamespace(candidate_id="valid_owner_atom", atom=atom)
    monkeypatch.setattr(dg, "_SEARCH_SURROGATE_OWNERS", ("polisyos.fake.DoesNotExist",))

    with pytest.raises(DesignGenerationError) as error:
        dg.rank_shadow_candidates_with_graph_causal_surrogate(
            [candidate],
            design_problem=_test_design_problem(),
            repo_root=REPO_ROOT,
        )

    assert error.value.code == "surrogate_owner_ref_unresolved"
    assert "polisyos.fake.DoesNotExist" in str(error.value)


@pytest.mark.asyncio
async def test_fake_surrogate_owner_ref_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise N4's actual candidate-to-ranker bridge with a bounded unit-* reference."""
    from polisyos.runtime.quality.intervention_atom_binding import intervention_atom_content_hash

    monkeypatch.setenv("POLISYOS_N4_TERMINAL_SALVAGE_BACKOFF_BASE_S", "0")
    monkeypatch.setattr(
        dg, "build_credal_reference", _unit_credal_reference_for_candidate_generation
    )
    monkeypatch.setattr(dg, "_SEARCH_SURROGATE_OWNERS", ("polisyos.fake.DoesNotExist",))

    rank_inputs: list[Any] = []
    actual_ranker = dg.rank_shadow_candidates_with_graph_causal_surrogate

    def observe_then_call_actual_ranker(candidates: Any, **kwargs: Any) -> Any:
        """Capture real N4 inputs, then run the unchanged owner resolver and ranker."""

        rank_inputs.extend(candidates)
        return actual_ranker(candidates, **kwargs)

    monkeypatch.setattr(
        dg,
        "rank_shadow_candidates_with_graph_causal_surrogate",
        observe_then_call_actual_ranker,
    )
    recording = _recordings()[0]
    result = await generate_design_candidates_under_a(
        contract._design_problem(recording),
        model_id=SUPPORTED_GENERATION_MODEL_IDS[1],
        llm_client=TerminalCriticTransientClient(),
        repo_root=REPO_ROOT,
        min_diverse_candidates=1,
    )

    assert isinstance(result, dg.GenerationUnderAResult)
    assert result.status == "generation_unavailable"
    assert result.preflight.status == "supported"
    assert len(rank_inputs) == 1
    [candidate] = rank_inputs
    assert isinstance(candidate, dg.ShadowGeneratedCandidate)
    assert candidate.atom.status == "candidate_unverified"
    assert intervention_atom_content_hash(candidate.atom) == candidate.atom.content_hash
    assert len(result.degraded_artifacts) == 1
    assert result.degraded_artifacts[0].organ == "surrogate"
    assert result.degraded_artifacts[0].reason == (
        "surrogate_owner_ref_unresolved: polisyos.fake.DoesNotExist"
    )
    assert result.candidates == ()
    assert result.surrogate_rankings == ()
    assert result.llm_calls


@pytest.mark.asyncio
async def test_registered_default_credal_refusal_preempts_surrogate_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retain the real default-source refusal separately from the unit-* route."""
    recording = _scenario_input(_recordings()[0])
    monkeypatch.setattr(dg, "_SEARCH_SURROGATE_OWNERS", ("polisyos.fake.DoesNotExist",))

    result = await generate_design_candidates_under_a(
        contract._design_problem(recording),
        model_id=str(recording["model_id"]),
        llm_client=_scenario_replay_client(recording),
        repo_root=REPO_ROOT,
    )

    assert result.status == "generation_unavailable"
    assert result.preflight.status == "supported"
    assert len(result.degraded_artifacts) == 1
    assert result.degraded_artifacts[0].organ == "atom_binding"
    assert result.degraded_artifacts[0].reason == "credal_reference_unavailable: ValueError"
    assert "surrogate_owner_ref_unresolved" not in result.degraded_artifacts[0].reason
    assert result.llm_calls


def test_surrogate_score_below_certified_cannot_promote() -> None:
    with pytest.raises(ValueError, match="surrogate_below_certified_promoted"):
        SurrogateRanking(
            candidate_id="candidate_probe",
            trust_level="search_guiding",
            score=0.9,
            voi_estimate=0.9,
            promotion_allowed=True,
        )


def test_phase5_surrogate_rejects_fake_route_targets_without_certifying_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Names of observation families cannot substitute for owner route validation."""
    import copy
    from types import SimpleNamespace

    from polisyos.runtime.quality import intervention_substrate as owner

    bundle = owner.load_l6_intervention_substrate(REPO_ROOT)
    atom, _binding = owner._resolve_owner_atom_world_binding(
        bundle=bundle,
        operator_kind="budget_allocation_multiplier",
        raw_knob=bundle.knob_dictionary["budget_allocation_multiplier"],
        parameter_value=1.25,
    )
    candidate = SimpleNamespace(candidate_id="phase5_owner_atom", atom=atom)
    manifest = copy.deepcopy(bundle.observation_manifest)
    for row in manifest["routes"]:
        row["target_contract"] = {"contract_id": "phase5.nonexistent.contract"}
    broken = owner.replace_intervention_substrate_bundle(
        bundle,
        update={"observation_manifest": manifest},
    )
    monkeypatch.setattr(dg, "load_l6_intervention_substrate", lambda root: broken)
    result = dg.rank_shadow_candidates_with_graph_causal_surrogate(
        [candidate],
        design_problem=_test_design_problem(),
        repo_root=REPO_ROOT,
    )
    assert result[0].trust_level == "proposal_only"
    assert result[0].promotion_allowed is False
    assert not any(ref.startswith("observation_family:") for ref in result[0].feature_refs)


def test_fake_surrogate_owner_ref_resolver_rejects() -> None:
    with pytest.raises(DesignGenerationError, match="surrogate_owner_ref_unresolved"):
        dg._resolve_owner_symbol("polisyos.fake.DoesNotExist")


def test_skg_owner_uses_read_api_route_and_emits_canonical_owner_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.data_forge.read_api import academic

    owner = academic.SKGQuery
    owner_ref = "polisyos.data_forge.read_api.academic.SKGQuery"
    monkeypatch.setattr(dg, "_SEARCH_SURROGATE_OWNERS", (owner_ref,))

    module_name, symbol_name, resolved_owner = dg._resolve_owner_symbol(owner_ref)
    feature_refs = dg._resolved_surrogate_owner_feature_refs()

    assert resolved_owner is owner
    assert symbol_name == "SKGQuery"
    assert module_name == owner.__module__
    assert any(
        reference.startswith(f"skg_prior:{owner.__module__}.SKGQuery.")
        for reference in feature_refs
    )


def test_candidate_proposal_link_requires_matching_revalidated_l6_context_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    selected_substrate_source_context: Any,
) -> None:
    """Candidate linking rejects profile/context drift and forwards verified context."""
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateScenarioN5Config,
        CandidateScenarioSetToRule,
        CandidateSimulationContextInputs,
        CandidateSimulationScenarioProfile,
    )
    from polisyos.runtime.quality.cycle_substrate import cycle_job_profile_selection_ref
    from polisyos.runtime.quality.design_generation import N4CandidateProposalSource
    from polisyos.runtime.quality.intervention_substrate import (
        InterventionSubstrateError,
        replace_intervention_substrate_bundle,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import HorizonSpec

    problem, context = _current_education_cycle_context(selected_substrate_source_context)
    context_bundle = context.intervention_substrate
    assert context_bundle is not None
    rule = CandidateScenarioSetToRule(
        operator_kind="budget_allocation_multiplier",
        parameter_id="multiplier",
        target_world_slot="government.balance",
        unit_id="usd",
        minimum=1,
        maximum=2,
    )

    def profile_for(bundle, *, bypass_nested_validation: bool = False):
        context_fields = {
            "substrate_registry": context.substrate_registry,
            "selected_registry_entry_hashes": context.selected_registry_entry_hashes,
            "world_model_record": context.world_model_record,
            "intervention_substrate": bundle,
            "candidate_levers": context.candidate_levers,
            "transport_context": context.transport_context,
            "source_pack_content_hash": context.source_pack_content_hash,
            "substrate_input_content_hash": context.substrate_input_content_hash,
        }
        context_inputs = (
            CandidateSimulationContextInputs.model_construct(**context_fields)
            if bypass_nested_validation
            else CandidateSimulationContextInputs.model_validate(context_fields)
        )
        profile_fields = {
            "profile_id": "candidate_proposal_l6_bundle_probe",
            "profile_selection_ref": cycle_job_profile_selection_ref(problem),
            "context_inputs": context_inputs,
            "rule": rule,
            "n5": CandidateScenarioN5Config(
                budget_ref="candidate-proposal-l6-bundle-probe",
                horizon=HorizonSpec(start=0, end=0, step=1),
            ),
            "limitations": (
                "scenario_only",
                "real_profile_not_established",
                "real_time_not_established",
                "grounding_not_established",
                "s8_blocked",
                "n9_not_admitted",
            ),
        }
        if bypass_nested_validation:
            return CandidateSimulationScenarioProfile.model_construct(
                **profile_fields,
                content_hash="sha256:" + "0" * 64,
            )
        draft = CandidateSimulationScenarioProfile.model_construct(
            **profile_fields,
            content_hash="sha256:" + "0" * 64,
        )
        return CandidateSimulationScenarioProfile.model_validate(
            {
                **profile_fields,
                "content_hash": gy_content_hash(
                    draft.model_dump(mode="json", exclude={"content_hash"})
                ),
            }
        )

    proposal_bundle = _bundle(
        [
            InterventionSpec(
                intervention_id="candidate_proposal_l6_bundle_probe",
                kind=rule.operator_kind,
                target=_selector(),
                schedule=ScheduleSpec(start_step=0, duration_steps=1),
                params={rule.parameter_id: 1},
            )
        ]
    )
    proposal = N4CandidateProposalSource.model_construct(
        design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
        trinity_bundle=proposal_bundle,
    )
    link_inputs: list[object] = []

    def stop_after_verified_route(
        _proposal_bundle,
        *,
        intervention_id: str,
        repo_root: Path | None = None,
        substrate_bundle=None,
    ):
        del _proposal_bundle, intervention_id, repo_root
        link_inputs.append(substrate_bundle)
        raise InterventionSubstrateError("candidate_proposal_link_probe_complete")

    monkeypatch.setattr(
        "polisyos.runtime.quality.intervention_substrate._link_candidate_scenario_with_scope",
        stop_after_verified_route,
    )

    valid_sibling = replace_intervention_substrate_bundle(
        context_bundle,
        update={
            "policy_scenario_templates": {
                **context_bundle.policy_scenario_templates,
                "probe": {"content": "different but valid L6 view"},
            }
        },
    )
    assert valid_sibling.content_hash != context_bundle.content_hash
    mismatched_profile = profile_for(valid_sibling)
    assert (
        mismatched_profile.context_inputs.intervention_substrate.content_hash
        != context_bundle.content_hash
    )
    assert (
        dg.build_candidate_scenario_proposal_candidate(
            proposal,
            problem=problem,
            profile=mismatched_profile,
            context=context,
            repo_root=tmp_path,
        )
        is None
    )
    assert link_inputs == []

    forged_same_claim = context_bundle.model_copy(
        update={
            "knob_dictionary": {
                **context_bundle.knob_dictionary,
                "probe_marker": {"operator": "budget_allocation_multiplier"},
            }
        }
    )
    assert forged_same_claim.content_hash == context_bundle.content_hash
    forged_profile = profile_for(forged_same_claim, bypass_nested_validation=True)
    assert (
        dg.build_candidate_scenario_proposal_candidate(
            proposal,
            problem=problem,
            profile=forged_profile,
            context=context,
            repo_root=tmp_path,
        )
        is None
    )
    assert link_inputs == []

    matching_profile = profile_for(context_bundle)
    assert {
        "scenario_only",
        "real_profile_not_established",
        "real_time_not_established",
        "grounding_not_established",
        "s8_blocked",
        "n9_not_admitted",
    }.issubset(matching_profile.limitations)
    assert (
        dg.build_candidate_scenario_proposal_candidate(
            proposal,
            problem=problem,
            profile=matching_profile,
            context=context,
            repo_root=tmp_path,
        )
        is None
    )
    assert len(link_inputs) == 1
    assert link_inputs[0].content_hash == context_bundle.content_hash


def test_strangle_receipts_recompute_as_strangled() -> None:
    assert validate_design_generation_strangle_receipts(REPO_ROOT) == ()


def test_policy_verified_fixture_strangle_has_zero_live_callers() -> None:
    receipt = next(
        item
        for item in dg.design_generation_strangle_receipts(REPO_ROOT)
        if item["predecessor_ref"]
        == "scientist.validation.policy_verified.mock_formalizer_tax_subsidy"
    )

    assert receipt["status"] == "strangled", receipt["remaining_callers"]
    assert receipt["remaining_callers"] == []
    assert receipt["disposition"] == "supplied_real_or_typed_refusal"


def test_nl_mock_generator_strangle_has_zero_live_callers() -> None:
    receipt = next(
        item
        for item in dg.design_generation_strangle_receipts(REPO_ROOT)
        if item["predecessor_ref"] == "runtime.http.nl_pipeline.none_to_mock_generator_fork"
    )

    assert receipt["status"] == "strangled", receipt["remaining_callers"]
    assert receipt["remaining_callers"] == []
    assert receipt["disposition"] == "contract_testing_only"


def test_s2_fixed_candidate_strangle_is_behaviorally_data_derived() -> None:
    receipt = next(
        item
        for item in dg.design_generation_strangle_receipts(REPO_ROOT)
        if item["predecessor_ref"]
        == "pdc._impl.layer2_design_search.fixed_credit_guarantee_candidate"
    )

    assert receipt["status"] == "strangled", receipt["remaining_callers"]
    assert receipt["remaining_callers"] == []
    assert receipt["disposition"] == "input_derived_candidate_space"


def test_recording_fixture_is_problem_variant_not_authored_constant() -> None:
    recordings = _recordings()
    first = str(recordings[0]["response"]["raw_response"])
    second = str(recordings[1]["response"]["raw_response"])
    assert recordings[0]["response"]["prompt_hash"]
    assert recordings[1]["response"]["prompt_hash"]
    assert "__draft_interventions__" not in first
    assert "__draft_interventions__" not in second
    assert first != second


def test_default_n4_stack_imports_canonical_intervention_owners() -> None:
    from polisyos.runtime.quality import design_generation
    from polisyos.runtime.quality.intervention_substrate import (
        intervention_generation_registry_bundle,
        production_composed_world_model_record,
    )

    assert callable(intervention_generation_registry_bundle)
    assert callable(production_composed_world_model_record)
    assert design_generation.intervention_generation_registry_bundle is (
        intervention_generation_registry_bundle
    )


def test_design_generation_reexports_canonical_grounding_disposition_kind() -> None:
    from polisyos.runtime.quality import design_generation
    from polisyos.runtime.quality.grounding_disposition_vocab import (
        GroundingDispositionKind,
    )

    assert design_generation.GroundingDispositionKind is GroundingDispositionKind


def test_design_generation_has_one_grounding_disposition_owner() -> None:
    module = ast.parse(DESIGN_GENERATION_PATH.read_text(encoding="utf-8"))

    assert _imports_name_from(
        module,
        "polisyos.runtime.quality.grounding_disposition_vocab",
        "GroundingDispositionKind",
    )
    assert not _assigns_module_name(module, "GroundingDispositionKind")


def test_formalizer_path_requires_matching_recorded_response() -> None:
    bundle = _bundle([_intervention("recorded")])

    assert (
        trinity_bundle_formalizer_generator_path(
            bundle,
            recorded_calls=(_formalizer_call(parsed_json=bundle.model_dump(mode="json")),),
        )
        == "model_generated"
    )


def test_formalizer_path_without_record_is_typed_unrecorded() -> None:
    assert (
        trinity_bundle_formalizer_generator_path(
            _bundle([_intervention("unrecorded")]),
            recorded_calls=(),
        )
        == "path_unrecorded"
    )


def test_formalizer_path_with_unusable_record_is_typed_unrecorded() -> None:
    assert (
        trinity_bundle_formalizer_generator_path(
            _bundle([_intervention("unusable")]),
            recorded_calls=(_formalizer_call(parsed_json={"not": "trinity"}),),
        )
        == "path_unrecorded"
    )


def test_formalizer_path_mismatched_record_is_degraded() -> None:
    returned = _bundle([_intervention("returned")])
    recorded = _bundle([_intervention("different")])

    assert (
        trinity_bundle_formalizer_generator_path(
            returned,
            recorded_calls=(_formalizer_call(parsed_json=recorded.model_dump(mode="json")),),
        )
        == "degraded_mock_fallback"
    )


def test_formalizer_path_requires_the_actual_supported_schema_version() -> None:
    bundle = _bundle([_intervention("schema_version")])
    recorded_payload = bundle.model_dump(mode="json")
    call = _formalizer_call(parsed_json=recorded_payload)
    assert (
        trinity_bundle_formalizer_generator_path(bundle, recorded_calls=(call,))
        == "model_generated"
    )

    recorded_payload["schema_version"] = "1.1"
    with pytest.raises(ValidationError, match="schema_version"):
        TrinityBundle.model_validate(recorded_payload)
    assert (
        trinity_bundle_formalizer_generator_path(
            bundle, recorded_calls=(_formalizer_call(parsed_json=recorded_payload),)
        )
        == "path_unrecorded"
    )


def test_formalizer_path_replays_live_payload_normalization() -> None:
    bundle = _bundle([_intervention("normalized_replay")])
    rooted_payload = bundle.model_dump(mode="json")
    rooted_payload["problem_frame"]["unknown_extra_for_probe"] = "strip-me"
    recorded_payload = {
        "schema_version": "1.0",
        "root": rooted_payload,
    }

    assert (
        trinity_bundle_formalizer_generator_path(
            bundle,
            recorded_calls=(_formalizer_call(parsed_json=recorded_payload),),
        )
        == "model_generated"
    )


@pytest.mark.asyncio
async def test_unrecorded_formalizer_path_salvages_only_from_matching_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = _bundle([_intervention("salvaged")])
    recording_client = dg.RecordingLLMClient(
        object(),
        model_id=SUPPORTED_GENERATION_MODEL_IDS[1],
    )

    class MatchingRetryFormalizer:
        attempts = 0

        async def formalize(self, draft: object) -> TrinityBundle:
            self.attempts += 1
            recording_client.calls.append(
                _formalizer_call(parsed_json=bundle.model_dump(mode="json"))
            )
            return bundle

    formalizer = MatchingRetryFormalizer()
    monkeypatch.setenv("POLISYOS_N4_TERMINAL_SALVAGE_RETRIES", "1")
    monkeypatch.setenv("POLISYOS_N4_TERMINAL_SALVAGE_BACKOFF_BASE_S", "0")

    returned, path = await dg._salvage_formalizer_terminal(
        formalizer=formalizer,
        draft=object(),
        recording_client=recording_client,
        terminal_start=0,
        current_bundle=bundle,
        current_path="path_unrecorded",
    )

    assert formalizer.attempts == 1
    assert returned == bundle
    assert path == "model_generated", f"formalizer_{path}"


def _generated_result_payload_for_rank_validation() -> dict[str, Any]:
    contract_payload = json.loads((REPO_ROOT / contract.OUTPUT_PATH).read_text(encoding="utf-8"))
    return copy.deepcopy(
        next(
            result
            for result in contract_payload["generation_results"]
            if result.get("status") == "generated" and result.get("candidates")
        )
    )


@pytest.mark.parametrize(
    ("mutation", "error_code"),
    [
        ("missing", "surrogate_ranking_coverage_incomplete"),
        ("duplicate", "surrogate_ranking_duplicate_candidate_id"),
        ("foreign", "surrogate_ranking_foreign_candidate"),
    ],
)
def test_generated_n4_result_requires_exact_unique_ranking_coverage(
    mutation: str, error_code: str
) -> None:
    payload = _generated_result_payload_for_rank_validation()
    rankings = payload["surrogate_rankings"]
    if mutation == "missing":
        rankings.pop()
    elif mutation == "duplicate":
        rankings.append(copy.deepcopy(rankings[0]))
    else:
        foreign = copy.deepcopy(rankings[0])
        foreign["candidate_id"] = "candidate_foreign_rank_coverage"
        rankings.append(foreign)

    with pytest.raises(ValueError, match=error_code):
        dg.GenerationUnderAResult.model_validate(payload)


def test_generated_n4_result_preserves_explicit_zero_ranking() -> None:
    payload = _generated_result_payload_for_rank_validation()
    for ranking in payload["surrogate_rankings"]:
        ranking["score"] = 0.0
        ranking["voi_estimate"] = 0.0

    result = dg.GenerationUnderAResult.model_validate(payload)
    candidate_ids = {candidate.candidate_id for candidate in result.candidates}
    rankings_by_candidate = {
        ranking.candidate_id: (ranking.score, ranking.voi_estimate)
        for ranking in result.surrogate_rankings
    }

    assert candidate_ids == set(rankings_by_candidate)
    assert set(rankings_by_candidate.values()) == {(0.0, 0.0)}


def test_declared_outcome_unit_requires_exact_world_owner_and_keeps_unknown_unbound() -> None:
    """A declaration does not mint a unit; only the selected exact slot can bind it."""
    from polisyos.runtime.quality.world_model_record import (
        PolicySlotBinding,
        WorldModelRecord,
        world_model_record_content_hash,
    )
    from tests.unit.runtime.quality.test_value_gate import _avg_income_problem, _world_record

    problem = _avg_income_problem()
    payload = problem.model_dump(mode="python")
    payload["schema_version"] = "policyos.runtime.design_problem.v3"
    payload["outcome_of_interest"].update(
        measurement_unit="m", conditioning_variables=["income_covariate"]
    )
    problem = DesignProblem.model_validate(payload)
    old_world = _world_record()
    fields = old_world.model_dump(mode="python", exclude={"world_model_record_id", "content_hash"})
    fields["policy_slot_map"] = (
        *old_world.policy_slot_map,
        PolicySlotBinding(
            slot_id="avg_income",
            state_path="market.total_supply",
            unit="m",
            entity_scope="synthetic_household",
            temporal_granularity="annual",
        ),
    )
    draft = WorldModelRecord.model_construct(
        world_model_record_id="world_model_record_0000000000000000",
        content_hash="sha256:" + "0" * 64,
        **fields,
    )
    digest = world_model_record_content_hash(draft)
    world = WorldModelRecord(
        **fields,
        content_hash=digest,
        world_model_record_id="world_model_record_" + digest.removeprefix("sha256:")[:16],
    )
    assert dg._declared_outcome_unit_from_world(problem, world) == "m"
    assert dg._declared_outcome_unit_from_world(problem, old_world) is None
    assert dg._declared_outcome_unit_from_world(problem, None) is None
    assert dg._declared_outcome_unit_from_world(_avg_income_problem(), world) is None
    wrong = problem.model_copy(
        update={
            "outcome_of_interest": problem.outcome_of_interest.model_copy(
                update={"measurement_unit": "km"}
            )
        }
    )
    with pytest.raises(DesignGenerationError, match="n4_outcome_measurement_unit_mismatch"):
        dg._declared_outcome_unit_from_world(wrong, world)


def test_native_retained_candidate_refuses_unowned_input_before_grounding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request-shaped object cannot supply an action owner or reach CGF."""

    def unexpected_grounding(*_args: object, **_kwargs: object) -> None:
        pytest.fail("unowned candidate reached the credal-reference owner")

    monkeypatch.setattr(dg, "build_credal_reference", unexpected_grounding)
    with pytest.raises(DesignGenerationError, match="native_retained_candidate_owner_untyped"):
        dg.requalify_retained_native_candidate(
            owner=object(),
            handoff=object(),
            problem=_test_design_problem(),
            repo_root=tmp_path,
        )


@pytest.mark.parametrize("kind", ["unknown_blocked", "non_binding_abstain"])
def test_native_retained_candidate_returns_real_unbound_disposition(kind: str) -> None:
    """Neither abstention nor an unknown grounding can issue a selected candidate."""
    disposition = dg.GroundingDispositionRecord(
        proposal_id="gy_n4.retained",
        raw_candidate_hash="sha256:" + "1" * 64,
        disposition=kind,
        selected_relation="unknown",
        legacy_exact_match="would_reject",
        certificate_chain=dg.GroundingCertificateChain(
            cg1_certificate_id="cg1-retained",
            cg1_content_hash="sha256:" + "2" * 64,
        ),
    )
    with pytest.raises(dg.NativeRetainedCandidateGroundingRefusalError) as refusal:
        dg._require_one_native_retained_candidate((), (disposition,))
    assert refusal.value.code == "native_retained_candidate_grounding_not_bound"
    assert refusal.value.disposition == disposition
    assert refusal.value.disposition.status == "candidate_unverified"


def test_native_retained_cg4_failure_is_not_reported_as_no_risk() -> None:
    """The old path stays compatible; retained Native must record real CG4 output."""

    class UnavailablePhrasingOwner:
        def run_pipeline(self, *_args: object, **_kwargs: object) -> object:
            raise ValueError("owner_unavailable")

    owner = UnavailablePhrasingOwner()
    assert dg._cg4_proxy_gap_records(owner, {}, proposal_id="retained") == (None, None)
    with pytest.raises(DesignGenerationError, match="native_retained_candidate_cg4_unavailable"):
        dg._cg4_proxy_gap_records(owner, {}, proposal_id="retained", run_capture=[])
