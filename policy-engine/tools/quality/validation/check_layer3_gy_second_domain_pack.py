#!/usr/bin/env python3
"""Build and verify the owner-derived GY-N10a second-domain substrate pack.

The tool intentionally owns only frozen evidence artifacts. It does not create
an S0/L6 registry or alter runtime behavior: when an existing owner cannot
persist or consume an education-domain fact, the output records a typed gap.
"""

from __future__ import annotations

from time import perf_counter as _timing_perf_counter

_TIMING_STARTED_AT = _timing_perf_counter()

# Completed-work terminals per mode, owned here because this module's own return mapping is the
# only place that knows them. ``--corrupt-field-drift-check`` reports "fail" when every expected
# mutation was DETECTED (the correct outcome) and exits 1; exit 2 means a mutation was missed.
# Every other mode keeps the default {0}. See the exit mapping at the foot of this file.
TIMING_HEALTHY_TERMINAL_EXIT_CODES: dict[str, list[int]] = {
    "corrupt-field-drift-check": [1],
}

import argparse
import ast
import asyncio
import copy
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Literal

import duckdb
from pydantic import TypeAdapter

from tools.lib.timing import parse_args_for_timing, run_timed_entrypoint
from tools.quality.validation.universality_preflight import installed_universality_history

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from polisyos.data_requirement import (
    DataQualityMinimums,
    DataRequirementScope,
    DataRequirementSpec,
)
from polisyos.foundry.methods.catalog.dependency_profile import (
    DependencyEnvironmentDiagnosticCase,
    DependencyEnvironmentDiagnosticResult,
    DependencyProfileDiscriminant,
)

if TYPE_CHECKING:
    from polisyos.foundry.methods.catalog.dependency_evidence import DigestDomain, DomainDigest
    from tools.quality.validation.substrate_source_context import CandidateSubstrateSourceContext

from polisyos.pdc import (
    GY_COMPARISON_PROJECTION_LEGACY_SCHEMA_VERSION,
    GY_COMPARISON_PROJECTION_SCHEMA_VERSION,
    GY_VERIFICATION_COMPARISON_LEGACY_RULE_VERSION,
    GY_VERIFICATION_COMPARISON_RULE_VERSION,
    GyComparisonAdmission,
    GyComparisonProjectionPlan,
    SearchTerminalKind,
    build_gy_comparison_projection_plan,
    build_gy_comparison_projection_plan_from_manifest,
    gy_comparison_content_hash,
    gy_content_hash,
    is_gy_content_hash_excluded_field,
    overlay_gy_shared_operational_leaves,
)
from polisyos.runtime.quality.acquisition_planner import (
    AcquisitionReceipt,
    AcquisitionWorldSnapshot,
    RealAcquisitionOwnerGateway,
    run_acquisition_closed_loop,
    validate_acquisition_receipt,
)
from polisyos.runtime.quality.cycle_substrate import (
    CandidateLeverEvidence,
    CycleSubstrateContext,
    TransportContextEvidence,
    TransportCovariateObservation,
    build_cycle_substrate_context,
    cycle_substrate_context_binding_hash,
)
from polisyos.runtime.quality.design_generation import (
    DesignGenerationOrganRun,
    EffectiveGenerationRuntimeConfig,
    generate_design_candidate_bundle_under_a,
)
from polisyos.runtime.quality.design_problem import (
    AuthorityProfile,
    CandidateLever,
    CandidateLeverSpace,
    DesignConstraint,
    DesignObjective,
    DesignProblem,
    DesignStakeholder,
    EvidenceAcquisitionNeeds,
    EvidenceNeed,
    JurisdictionTimeSemantics,
    NLProvenance,
    OutcomeOfInterest,
)
from polisyos.runtime.quality.generation_cycle import (
    GenerationCycleController,
    GenerationCycleRun,
    _build_boundary_world_model_record,
    is_value_panel_shape,
    validate_generation_cycle_run,
    validate_generation_cycle_run_history,
)
from polisyos.runtime.quality.grounding_admission import GroundingAdmissionLedger
from polisyos.runtime.quality.intervention_substrate import (
    InterventionLeverRefusal,
    InterventionSubstrateBundle,
    InterventionSubstrateError,
    load_l6_intervention_substrate,
    resolve_intervention_lever,
)
from polisyos.runtime.quality.promotion_sequence import (
    canonical_promotion_verification_comparison_owner_rule_registry,
)
from polisyos.runtime.quality.substrate_registry import (
    DEFAULT_L2_SCHOLAR_KG_PATH,
    SubstrateRegistry,
    build_substrate_registry,
    build_substrate_registry_from_existing_catalogs,
    default_substrate_catalog_paths,
)
from polisyos.runtime.quality.world_model_record import WorldModelRecord
from polisyos.scientist.orchestration.engine.budget import BudgetLimit, BudgetState
from tools.quality.validation.check_layer3_gy_design_generation_contract import (
    RecordedGenerationReplayClient,
    _recorded_runtime_environment_values,
)
from tools.quality.validation.layer3_gy_second_domain_receipt_payloads import (
    _canonical_json,
    _hash,
    _json_row,
    _json_value,
    _list_of_mappings,
    _list_of_strings,
    _mapping,
    _n7_content_time_paths,
    _n7_operational_metadata,
    _n7_owner_evidence_hash,
    _n7_owner_evidence_projection,
    _n7_owner_response_hash,
    _n7_pack_entry_rejection_reason,
    _reconstruct_n7_receipt_payload,
)

SCHEMA_VERSION = "policyos.policy_design_case.layer3_gy_second_domain_pack.v1"
RULE_VERSION = "policyos.layer3.gy.n10a.owner_derived_second_domain_pack.v1"
PRODUCER = "tools.quality.validation.check_layer3_gy_second_domain_pack"
VALIDATOR_ID = "policyos.layer3.gy.n10a.second-domain-pack"
CENSUS_OUTPUT = "architecture/policy_design_case/layer3_gy_second_domain_census.json"
PACK_OUTPUT = "architecture/policy_design_case/layer3_gy_second_domain_pack.json"
SMOKE_PROBLEM_OUTPUT = (
    "architecture/policy_design_case/layer3_gy_second_domain_smoke_design_problem.json"
)
CYCLE_TRACE_OUTPUT = (
    "architecture/policy_design_case/layer3_gy_second_domain_cycle_entry_trace.json"
)
GAP_REPORT_OUTPUT = "architecture/policy_design_case/layer3_gy_second_domain_free_grow_gaps.json"
N4_CAPTURE_MODEL_ID = "moonshotai/Kimi-K2.6"
_N4_LIVE_CAPTURE_ENV = {
    "POLISYOS_LLM_GATEWAY_TIMEOUT_S": "300",
    "POLISYOS_LLM_GATEWAY_MAX_RETRIES": "3",
    "POLISYOS_DRAFTER_PASS_TIMEOUT_S": "300",
    "POLISYOS_DRAFTER_PASS_RETRY_COUNT": "3",
    "POLISYOS_FORMALIZER_LLM_TIMEOUT_S": "300",
    "POLISYOS_FORMALIZER_LLM_RETRIES": "5",
    "POLISYOS_CRITIC_LLM_TIMEOUT_S": "300",
    "POLISYOS_CRITIC_LLM_RETRIES": "5",
    "POLISYOS_N4_TERMINAL_SALVAGE_RETRIES": "2",
    "POLISYOS_N4_TERMINAL_SALVAGE_BACKOFF_BASE_S": "10",
    "POLISYOS_N4_PREWARM_CG1_INDEX": "1",
    "POLISYOS_LLM_CACHE_TTL_S": "300",
    "POLISYOS_LLM_CACHE_MAXSIZE": "128",
    "POLISYOS_FORMALIZER_SCHEMA_HEALING_MODE": "audit",
    "POLISYOS_GY_N4_LEVER_SLICE_TOP_K": "20",
    "POLISYOS_GY_N4_LEVER_SLICE_MAX_CHARS": "3000",
}
_CONTROLLED_N7_ENV = {
    "POLISYOS_RETRIEVAL_FASTLANE_ENABLED": "true",
    "POLISYOS_RETRIEVAL_EXPLORE_ENABLED": "true",
}
_CONTROLLED_N7_PROJECTION_ENV = {
    "POLISYOS_RETRIEVAL_FASTLANE_ENABLED": "<default:true>",
    "POLISYOS_RETRIEVAL_EXPLORE_ENABLED": "<default:true>",
}
N10A_BASE_COMMIT = "26cc7cc03efc9da44362dc2914a5bde8ac8f7e73"
N10A_PROOF_HEAD_COMMIT = "d8a8cf076da6233c66b0a90010647c0d437e81c4"
_LEGACY_UNBOUND_N7_PACK_MANIFEST_HASHES = frozenset(
    {"sha256:11fd6c07ed2a68d09fc71f29734bc5d96a972fb43524e4d328446abb6939f04f"}
)
_SUBSTRATE_REGISTRY_OWNER = "runtime.quality.substrate_registry"
_SUBSTRATE_REGISTRY_PRODUCER = (
    "polisyos.runtime.quality.substrate_registry.build_substrate_registry_from_existing_catalogs"
)
_CYCLE_SUBSTRATE_MUTATION_EXPECTED_CODES = {
    "coordinated_query_rewrite": "cycle_substrate_registry_query_census_mismatch",
    "coherent_registry_forgery": "cycle_substrate_registry_owner_rederive_mismatch",
    "registry_version_rewrite": "cycle_substrate_registry_version_id_mismatch",
    "lever_registry_binding_rewrite": "cycle_substrate_lever_registry_binding_mismatch",
    "alternate_valid_l2_repoint": ("cycle_substrate_registry_selected_entry_not_query_owner"),
}
_SMOKE_TERMINAL_MUTATION_EXPECTED_CODES = {
    "terminal_execution_status": "smoke_terminal_not_honest",
    "promotion_verification_boundary": "smoke_promotion_verification_boundary_invalid",
}

ARTIFACT_OUTPUTS = (
    CENSUS_OUTPUT,
    PACK_OUTPUT,
    SMOKE_PROBLEM_OUTPUT,
    CYCLE_TRACE_OUTPUT,
    GAP_REPORT_OUTPUT,
)

_ARTIFACT_WRITE_SPECS = (
    (CENSUS_OUTPUT, "census", "census_content_hash", "exact_or_operational_reconciled"),
    (PACK_OUTPUT, "pack", "manifest_content_hash", "declared_live_rederived"),
    (
        SMOKE_PROBLEM_OUTPUT,
        "smoke_problem",
        "smoke_problem_content_hash",
        "exact_or_operational_reconciled",
    ),
    (
        CYCLE_TRACE_OUTPUT,
        "cycle_trace",
        "trace_content_hash",
        "producer_comparison_reconciled",
    ),
    (GAP_REPORT_OUTPUT, "gaps", "gap_report_content_hash", "declared_live_rederived"),
)
_WRITE_TRANSITION_SCHEMA_VERSION = "policyos.gy.n10a.write_transition.v1"

_CONTENT_HASH_ALLOWED_EXCLUSIONS: dict[str, frozenset[str]] = {
    "census_content_hash": frozenset({"runtime_metrics"}),
    "manifest_content_hash": frozenset({"runtime_metrics"}),
    "trace_content_hash": frozenset({"runtime_metrics"}),
}

_COMPARISON_IDENTITY_FIELDS = frozenset(
    {
        "comparison_content_hash",
        "comparison_admission_manifest",
        "comparison_projection_schema_version",
        "comparison_rule_version",
    }
)

_TASK_SCOPE_ALLOWED_EXACT = frozenset(
    {
        "architecture/generated_artifacts.toml",
        "architecture/policy_design_case/layer3_gy_generation_cycle_disposition_ledger.json",
        "docs/reference/generated-artifacts.md",
        "docs/superpowers/plans/2026-07-09-second-domain-pack.md",
        "docs/superpowers/plans/2026-07-10-second-domain-pack-provenance-repair.md",
        "docs/superpowers/specs/2026-07-09-second-domain-pack-design.md",
        "docs/superpowers/specs/2026-07-10-second-domain-pack-provenance-repair-design.md",
        "tests/unit/runtime/quality/test_second_domain_pack.py",
        "tools/quality/validation/check_layer3_gy_second_domain_pack.py",
    }
)
_TASK_SCOPE_ALLOWED_PREFIXES = ("architecture/policy_design_case/layer3_gy_second_domain_",)

_CANDIDATE_SPECS: dict[str, dict[str, tuple[str, ...]]] = {
    "health": {
        "l1_canonical_vars": (
            "health_outcomes",
            "vaccination_coverage",
            "life_expectancy",
            "neonatal_mortality",
            "noncommunicable_disease_mortality",
            "tuberculosis_incidence",
            "infant_mortality",
            "hiv_prevalence",
            "malaria_incidence",
            "child_stunting",
        ),
        "l2_prefixes": ("health.",),
        "transport_tokens": ("burden", "coverage", "mortality", "incidence"),
    },
    "education": {
        "l1_canonical_vars": (
            "education_outcomes",
            "tertiary_enrollment",
            "preschool_enrollment",
            "school_quality",
            "years_of_schooling",
            "stem_graduates",
            "education_spending",
            "gender_parity_index",
        ),
        "l2_prefixes": ("education.",),
        "transport_tokens": ("spending", "quality", "schooling"),
    },
    "environment_energy_transition": {
        "l1_canonical_vars": (
            "emissions",
            "energy_mix",
            "energy_price",
            "energy_intensity",
            "air_quality_index",
            "electricity_access",
            "forest_cover",
            "water_stress",
        ),
        "l2_prefixes": ("climate.", "energy.", "environmental."),
        "transport_tokens": ("energy", "price", "intensity", "air_quality"),
    },
}


class OwnerDataUnavailableError(RuntimeError):
    """Raised when an owner database is absent from the caller's data mount."""


class GapWitnessTargetMissingError(RuntimeError):
    """Raised when a recorded free-grow seam no longer resolves in its owner."""


class SourceHashCheckoutPathError(ValueError):
    """Raised when evidence would bind a checkout-specific source path."""


@dataclass(frozen=True)
class GapWitnessSpec:
    """Canonical, segment-scoped source witness for one typed free-grow gap."""

    source_path: str
    symbol: str


@dataclass(frozen=True)
class HistoricalL2QueryEvidence:
    """Immutable N10a census evidence for the selected L2 owner query."""

    candidate_id: str
    query_id: str
    query_content_hash: str
    response_content_hash: str
    owner_query_source_ref: str


@dataclass(frozen=True, slots=True)
class DependencyDiscriminantReadResult:
    """N10a view of the shared Foundry discriminant and legacy N8 result."""

    governing_issues: tuple[dict[str, Any], ...]
    ambient_findings: tuple[dict[str, Any], ...]
    dependency_discriminant_content_ref: str | None
    profile_discriminant: DependencyProfileDiscriminant | None
    diagnostic_status: Literal["pass", "fail", "not_established"]
    diagnostic_first_case: DependencyEnvironmentDiagnosticCase | None

    @property
    def governing_result(self) -> tuple[dict[str, Any], ...]:
        """Return only the unchanged N8 governing bytes."""

        return self.governing_issues

    @property
    def content_ref(self) -> str | None:
        """Return the validated companion content reference, if received."""

        return self.dependency_discriminant_content_ref

    @property
    def discriminant_ref(
        self,
    ) -> DomainDigest[Literal[DigestDomain.DEPENDENCY_DISCRIMINANT]] | None:
        """Return the Foundry discriminant reference, if received."""

        if self.profile_discriminant is None:
            return None
        return self.profile_discriminant.discriminant_ref

    @property
    def status(self) -> Literal["pass", "fail", "not_established"]:
        """Return the ambient diagnostic status."""

        return self.diagnostic_status

    @property
    def first_case(self) -> DependencyEnvironmentDiagnosticCase | None:
        """Return the first ambient diagnostic case, if any."""

        return self.diagnostic_first_case


_DEPENDENCY_DIAGNOSTIC_RESULT_ADAPTER = TypeAdapter(DependencyEnvironmentDiagnosticResult)


def _dependency_diagnostic_status_and_case(
    *,
    content_ref: str | None,
    ambient_findings: Sequence[Mapping[str, Any]],
) -> tuple[
    Literal["pass", "fail", "not_established"],
    DependencyEnvironmentDiagnosticCase | None,
]:
    """Project the owner-validated ambient diagnostic without deciding N10a."""

    for finding in reversed(tuple(ambient_findings)):
        diagnostic = finding.get("diagnostic") or finding.get("current_diagnostic")
        if not isinstance(diagnostic, Mapping):
            continue
        parsed = _DEPENDENCY_DIAGNOSTIC_RESULT_ADAPTER.validate_json(
            json.dumps(diagnostic, sort_keys=True, separators=(",", ":"))
        )
        return parsed.status, getattr(parsed, "first_case", None)
    if content_ref is None or any(
        str(finding.get("code") or "").startswith("dependency_discriminant_diagnostic_")
        or str(finding.get("code") or "").startswith("dependency_environment_diagnostic_")
        for finding in ambient_findings
    ):
        return "not_established", None
    return "pass", None


def read_foundry_dependency_discriminant(
    *,
    repo_root: Path,
    companion: object | None = None,
    diagnostic_verification: object | None = None,
) -> DependencyDiscriminantReadResult:
    """Reopen the shared companion through the Foundry/N8 owner API.

    Args:
        repo_root: Appointed product root.
        companion: Exact companion object, mapping, or bytes. When omitted,
            the governed companion path is read once by this consumer.
        diagnostic_verification: Optional ambient diagnostic to reconcile.

    Returns:
        The exact legacy N8 governing result plus non-decisive diagnostic data.
    """

    from tools.quality.validation import check_layer3_gy_value_gate_contract as n8

    received = companion
    if received is None:
        try:
            received = (repo_root / n8.DEPENDENCY_DISCRIMINANT_OUTPUT_PATH).read_bytes()
        except OSError:
            received = b""
    owner_result = n8.validate_foundry_dependency_discriminant(
        repo_root=repo_root,
        companion=received,
        diagnostic_verification=diagnostic_verification,
    )
    status, first_case = _dependency_diagnostic_status_and_case(
        content_ref=owner_result.content_ref,
        ambient_findings=owner_result.ambient_findings,
    )
    return DependencyDiscriminantReadResult(
        governing_issues=owner_result.governing_issues,
        ambient_findings=owner_result.ambient_findings,
        dependency_discriminant_content_ref=owner_result.content_ref,
        profile_discriminant=owner_result.profile_discriminant,
        diagnostic_status=status,
        diagnostic_first_case=first_case,
    )


def dependency_environment_diagnostic_projection(
    result: DependencyDiscriminantReadResult,
) -> dict[str, Any]:
    """Render the ambient consumer result without changing governing fields."""

    discriminant_ref = result.discriminant_ref
    first_case = result.first_case
    return {
        "decision_role": "ambient_non_decisive",
        "content_ref": result.content_ref,
        "discriminant_ref": (
            discriminant_ref.model_dump(mode="json")
            if hasattr(discriminant_ref, "model_dump")
            else discriminant_ref
        ),
        "status": result.status,
        "first_case": (
            first_case.model_dump(mode="json") if hasattr(first_case, "model_dump") else first_case
        ),
    }


GAP_WITNESS_SPECS: dict[str, GapWitnessSpec] = {
    "s0_to_l6_world_slot_bridge_missing": GapWitnessSpec(
        source_path="src/polisyos/runtime/quality/intervention_substrate.py",
        symbol="resolve_intervention_lever",
    ),
    "owner_registration_derivation_missing": GapWitnessSpec(
        source_path="src/polisyos/runtime/quality/acquisition_planner.py",
        symbol="_project_owner_artifacts_into_world",
    ),
    "journal_raw_evidence_persistence_missing": GapWitnessSpec(
        source_path="src/polisyos/runtime/quality/acquisition_planner.py",
        symbol="run_acquisition_closed_loop",
    ),
    "s0_to_n4_l6_bridge_missing": GapWitnessSpec(
        source_path="src/polisyos/runtime/quality/design_generation.py",
        symbol="derive_lever_space_prompt_slice",
    ),
    "s0_to_n5_wmr_bridge_missing": GapWitnessSpec(
        source_path="src/polisyos/runtime/quality/generation_cycle.py",
        symbol="_build_boundary_world_model_record",
    ),
    "n8_transport_tuple_hardcode": GapWitnessSpec(
        source_path="src/polisyos/runtime/quality/generation_cycle.py",
        symbol="_build_candidate_selection_diagram",
    ),
    "n6_single_terminal_validation_gap": GapWitnessSpec(
        source_path="src/polisyos/runtime/quality/generation_cycle.py",
        symbol="validate_generation_cycle_run",
    ),
}


class _RecordedN4OwnerPort:
    """Replay a content-bound gateway capture through the canonical N4 owner."""

    def __init__(
        self,
        *,
        repo_root: Path,
        cycle_substrate_context: CycleSubstrateContext,
        capture: Mapping[str, Any],
        cached_organ_run: DesignGenerationOrganRun | None = None,
    ) -> None:
        self._repo_root = repo_root
        self._cycle_substrate_context = cycle_substrate_context
        self._capture = copy.deepcopy(dict(capture))
        self._cached_organ_run = cached_organ_run
        self.last_organ_run: DesignGenerationOrganRun | None = None

    async def __call__(
        self,
        problem: DesignProblem,
        *,
        cycle_index: int,
    ) -> object:
        """Invoke the real owner with recorded raw responses and effective config."""

        del cycle_index
        if self._cached_organ_run is not None:
            organ_run = self._cached_organ_run
            self._cached_organ_run = None
            if _n4_owner_result_projection(organ_run) != _mapping(
                self._capture.get("owner_result_projection")
            ):
                raise ValueError("education_n4_owner_cached_result_drift")
            self.last_organ_run = organ_run
            return organ_run.result
        client = RecordedGenerationReplayClient(self._capture)
        with _n4_recorded_runtime_environment(self._capture):
            organ_run = await generate_design_candidate_bundle_under_a(
                problem,
                model_id=str(self._capture.get("model_id") or ""),
                llm_client=client,
                repo_root=self._repo_root,
                cycle_substrate_context=self._cycle_substrate_context,
            )
        self.last_organ_run = organ_run
        return organ_run.result


_CYCLE_TRACE_CACHE: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}


@lru_cache(maxsize=4)
def _cached_owner_substrate_registry(repo_root: str) -> SubstrateRegistry:
    """Build the canonical S0 registry once per checkout for E1 reuse."""

    return build_substrate_registry_from_existing_catalogs(Path(repo_root))


def declared_outputs() -> list[str]:
    """Return every frozen artifact generated by this owner."""

    return list(ARTIFACT_OUTPUTS)


def build_live_bundle(
    repo_root: Path,
    *,
    expected_source_freeze: str | None = None,
    allow_live_n4_capture: bool = False,
    n4_capture_journal: Path | None = None,
    current_n4_capture: Mapping[str, Any] | None = None,
    current_n10a_inputs_only: bool = False,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> dict[str, Any]:
    """Re-derive the pack, current N10a inputs, or an offline trace from current N4."""

    with _temporary_environment(_CONTROLLED_N7_ENV):
        return _build_live_bundle(
            repo_root,
            expected_source_freeze=expected_source_freeze,
            allow_live_n4_capture=allow_live_n4_capture,
            n4_capture_journal=n4_capture_journal,
            current_n4_capture=current_n4_capture,
            current_n10a_inputs_only=current_n10a_inputs_only,
            source_context=source_context,
        )


def _build_live_bundle(
    repo_root: Path,
    *,
    expected_source_freeze: str | None = None,
    allow_live_n4_capture: bool = False,
    n4_capture_journal: Path | None = None,
    current_n4_capture: Mapping[str, Any] | None = None,
    current_n10a_inputs_only: bool = False,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> dict[str, Any]:
    """Re-derive the pack, or current N10a inputs or trace, from source owners."""

    started = time.monotonic()
    root = repo_root.resolve()
    if current_n4_capture is not None and (
        current_n4_capture.get("recording_source")
        != "live_gateway_journal_replayed_through_current_n4_owner"
        or "historical_replay_receipt" in current_n4_capture
    ):
        raise ValueError("education_n4_current_capture_source_invalid")
    if current_n10a_inputs_only and (
        current_n4_capture is not None or allow_live_n4_capture or n4_capture_journal is not None
    ):
        raise ValueError("education_n4_current_input_mode_conflict")
    owner_root = (
        source_context.require_source_owner_root(root) if source_context is not None else root
    )
    paths = _owner_paths(root, source_context=source_context)
    query_timings: dict[str, float] = {}
    census = _build_census(root, paths, query_timings, source_context=source_context)
    source_facts = _build_selected_domain_facts(
        root,
        paths,
        census,
        query_timings,
        source_context=source_context,
    )
    if current_n4_capture is None and not current_n10a_inputs_only:
        source_facts["n7_attempt"] = _load_historical_n7_attempt(
            root,
            source_facts,
        ) or _run_n7_live_attempt(root, source_facts)
    substrate_input = _build_cycle_substrate_input_projection(census, source_facts)
    smoke_problem = _build_smoke_problem(census, source_facts)
    problem = DesignProblem.model_validate(smoke_problem["design_problem"])
    cycle_substrate_context = _build_live_cycle_substrate_context(
        root,
        census=census,
        substrate_input=substrate_input,
        design_problem=problem,
        source_context=source_context,
    )
    if current_n10a_inputs_only:
        return {
            "census": census,
            "smoke_problem": smoke_problem,
            "cycle_substrate_context": cycle_substrate_context,
        }
    cycle_trace = _build_cycle_trace(
        root,
        smoke_problem,
        cycle_substrate_context=cycle_substrate_context,
        expected_source_freeze=expected_source_freeze,
        allow_live_n4_capture=allow_live_n4_capture,
        allow_historical_n4_replay=current_n4_capture is None,
        n4_capture_journal=n4_capture_journal,
        n4_owner_capture=current_n4_capture,
        source_context=source_context,
    )
    if current_n4_capture is not None:
        return {"census": census, "smoke_problem": smoke_problem, "cycle_trace": cycle_trace}
    gaps = _build_gap_report(
        root,
        source_facts,
        cycle_trace,
        expected_source_freeze=expected_source_freeze,
    )
    pack = _build_pack(
        root,
        census,
        source_facts,
        smoke_problem,
        cycle_trace,
        gaps,
        substrate_input,
    )
    return {
        "census": census,
        "pack": pack,
        "smoke_problem": smoke_problem,
        "cycle_trace": cycle_trace,
        "gaps": gaps,
        "runtime_metrics": {
            "wall_time_seconds": round(max(0.0, time.monotonic() - started), 6),
            "query_timings_seconds": query_timings,
            "owner_data_paths": {
                "l1_dcat": _repo_relative(paths["l1_dcat"], owner_root),
                "l2_skg": _repo_relative(paths["l2_skg"], owner_root),
            },
        },
    }


def validate_bundle_payloads(
    bundle: Mapping[str, Any],
    repo_root: Path,
    *,
    expected_source_freeze: str | None = None,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> list[dict[str, Any]]:
    """Validate frozen content, owner evidence, distinctness, and terminal honesty."""

    root = repo_root.resolve()
    if source_context is not None:
        source_context.require_source_owner_root(root)
    issues: list[dict[str, Any]] = []
    census = _mapping(bundle.get("census"))
    pack = _mapping(bundle.get("pack"))
    smoke_problem = _mapping(bundle.get("smoke_problem"))
    cycle_trace = _mapping(bundle.get("cycle_trace"))
    gaps = _mapping(bundle.get("gaps"))

    _validate_artifact_hash(census, "census_content_hash", issues)
    _validate_artifact_hash(pack, "manifest_content_hash", issues)
    _validate_artifact_hash(smoke_problem, "smoke_problem_content_hash", issues)
    _validate_artifact_hash(cycle_trace, "trace_content_hash", issues)
    issues.extend(_cycle_trace_comparison_identity_issues(cycle_trace))
    _validate_artifact_hash(gaps, "gap_report_content_hash", issues)

    if pack.get("census_content_hash") != census.get("census_content_hash"):
        issues.append({"code": "pack_census_ref_drift"})
    if pack.get("smoke_problem_content_hash") != smoke_problem.get("smoke_problem_content_hash"):
        issues.append({"code": "pack_smoke_problem_ref_drift"})
    if pack.get("cycle_trace_content_hash") != cycle_trace.get("trace_content_hash"):
        issues.append({"code": "pack_cycle_trace_ref_drift"})
    if pack.get("gap_report_content_hash") != gaps.get("gap_report_content_hash"):
        issues.append({"code": "pack_gap_report_ref_drift"})

    _validate_census_selection(census, issues)
    _validate_cycle_substrate_registry(
        root,
        census,
        pack,
        issues,
        source_context=source_context,
    )
    _validate_owner_derived_entries(census, pack, issues)
    _validate_n7_attempt(root, pack, issues)
    _validate_distinctness(root, pack, issues)
    _validate_coverage_denominators(census, pack, gaps, issues)
    _validate_gap_witnesses(root, gaps, issues)
    _validate_smoke_terminal(smoke_problem, cycle_trace, issues, pack=pack)
    _validate_stage_1_cycle_receipts(
        root,
        pack,
        cycle_trace,
        gaps,
        issues,
        expected_source_freeze=expected_source_freeze,
    )
    _validate_zero_engine_code(root, pack, issues)
    return issues


def validate(
    repo_root: Path,
    *,
    expected_source_freeze: str | None = None,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> dict[str, Any]:
    """Validate frozen artifacts without reopening external owner stores."""

    started = time.monotonic()
    root = repo_root.resolve()
    try:
        bundle = _load_frozen_bundle(root)
    except FileNotFoundError as exc:
        return {
            "status": "fail",
            "issues": [{"code": "second_domain_pack_artifact_missing", "error": str(exc)}],
            "wall_time_seconds": round(max(0.0, time.monotonic() - started), 6),
        }
    issues = validate_bundle_payloads(
        bundle,
        root,
        expected_source_freeze=expected_source_freeze,
        source_context=source_context,
    )
    census_metrics = _mapping(_mapping(bundle.get("census")).get("runtime_metrics"))
    return {
        "status": "pass" if not issues else "fail",
        "issues": issues,
        "wall_time_seconds": round(max(0.0, time.monotonic() - started), 6),
        "query_timings_seconds": _mapping(census_metrics.get("query_timings_seconds")),
    }


def rederive_audit(
    repo_root: Path,
    *,
    expected_source_freeze: str | None = None,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> dict[str, Any]:
    """Rebuild owner facts and require byte-for-byte agreement with frozen output."""

    started = time.monotonic()
    root = repo_root.resolve()
    try:
        frozen = _load_frozen_bundle(root)
        live = build_live_bundle(
            root,
            expected_source_freeze=expected_source_freeze,
            source_context=source_context,
        )
    except OwnerDataUnavailableError as exc:
        return {
            "status": "fail",
            "issues": [{"code": "owner_data_unavailable", "error": str(exc)}],
            "wall_time_seconds": round(max(0.0, time.monotonic() - started), 6),
        }
    issues = validate_bundle_payloads(
        live,
        root,
        expected_source_freeze=expected_source_freeze,
        source_context=source_context,
    )
    try:
        _reconcile_frozen_cycle_trace(
            live["cycle_trace"],
            root,
            _cycle_trace_plan_from_manifest(live["cycle_trace"]),
        )
    except ValueError as exc:
        if str(exc) != "gy_cycle_trace_comparison_admission_manifest_drift":
            raise
        issues.append({"code": str(exc)})
    _preserve_frozen_operational_metrics(live, root)
    for name in ("census", "pack", "smoke_problem", "cycle_trace", "gaps"):
        if _content_bound_canonical_json(live[name]) != _content_bound_canonical_json(frozen[name]):
            issues.append({"code": "owner_rederive_drift", "artifact": name})
    metrics = _mapping(live.get("runtime_metrics"))
    n7_metrics = _mapping(_mapping(live.get("pack")).get("runtime_metrics")).get("n7_acquisition")
    return {
        "status": "pass" if not issues else "fail",
        "issues": issues,
        "wall_time_seconds": round(max(0.0, time.monotonic() - started), 6),
        "query_timings_seconds": _mapping(metrics.get("query_timings_seconds")),
        "n7_capture_operational_metadata": {
            "receipt_generated_at": _mapping(n7_metrics).get("receipt_generated_at"),
            "planner_report_generated_at": _mapping(n7_metrics).get("planner_report_generated_at"),
            "owner_capture_times": _mapping(n7_metrics).get("owner_capture_times"),
        },
    }


def corrupt_field_drift_check(
    repo_root: Path,
    *,
    expected_source_freeze: str | None = None,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> dict[str, Any]:
    """Exercise owner provenance, distinctness, terminal, and code-scope mutations."""

    started = time.monotonic()
    root = repo_root.resolve()
    bundle = _load_frozen_bundle(root)
    corrupted = copy.deepcopy(bundle)
    components = _mapping(corrupted["pack"].get("components"))
    lever_component = _mapping(components.get("lever_vocabulary"))
    lever_entries = _list_of_mappings(lever_component.get("entries"))
    lever_entries.append(
        {
            "lever_id": "hand_authored_entry",
            "instrument": "hand.authored",
            "status": "candidate_unbound",
        }
    )
    lever_entries.append(
        {
            "lever_id": "first_vertical_lever",
            "instrument": _first_vertical_control_instrument(root),
            "status": "candidate_unbound",
        }
    )
    lever_component["entries"] = lever_entries
    components["lever_vocabulary"] = lever_component
    corrupted["pack"]["components"] = components
    outcomes_component = _mapping(components.get("outcomes"))
    outcome_entries = _list_of_mappings(outcomes_component.get("entries"))
    if outcome_entries:
        outcome_entries[0]["canonical_var"] = "avg_income"
    if len(outcome_entries) > 1:
        outcome_entries[1]["dataset_ids"] = ["spoofed-dataset-id"]
    outcomes_component["entries"] = outcome_entries
    components["outcomes"] = outcomes_component
    transport_component = _mapping(components.get("transport_context"))
    covariates = _list_of_mappings(transport_component.get("covariates"))
    if covariates:
        covariates[0]["canonical_var"] = "state_capacity"
    transport_component["covariates"] = covariates
    components["transport_context"] = transport_component
    corrupted["pack"]["components"] = components
    registry_owner = _mapping(
        _mapping(corrupted["pack"].get("owner_query_results")).get("s0_registry")
    )
    registry_payload = _mapping(registry_owner.get("registry_payload"))
    registry_entries = _list_of_mappings(registry_payload.get("entries"))
    if registry_entries:
        registry_entries[0]["family_id"] = "corrupt_drift_shaped_family"
        registry_payload["entries"] = registry_entries
        registry_owner["registry_payload"] = registry_payload
        corrupted["pack"]["owner_query_results"]["s0_registry"] = registry_owner
    addressing = _mapping(corrupted["pack"].get("content_addressing"))
    addressing["historical_source_pack_content_hash"] = corrupted["pack"].get(
        "manifest_content_hash"
    )
    corrupted["pack"]["content_addressing"] = addressing
    stage_attempts = _mapping(corrupted["cycle_trace"].get("stage_attempts"))
    stage_generation = _mapping(stage_attempts.get("generation"))
    stage_generation["generation_channel"] = "grammar_fallback"
    stage_attempts["generation"] = stage_generation
    stage_grounding = _mapping(stage_attempts.get("grounding"))
    stage_grounding["lever_resolution_content_hash"] = "sha256:" + "0" * 64
    stage_grounding["context_binding_hash"] = "sha256:" + "7" * 64
    stage_attempts["grounding"] = stage_grounding
    stage_world = _mapping(stage_attempts.get("world_model"))
    stage_world["object_identity_reused"] = False
    stage_attempts["world_model"] = stage_world
    corrupted["cycle_trace"]["stage_attempts"] = stage_attempts
    code_scope = _mapping(corrupted["pack"].get("zero_engine_code"))
    code_scope["proof_head_commit"] = "HEAD"
    code_scope["changed_engine_paths"] = ["src/polisyos/runtime/quality/fabricated.py"]
    code_scope["out_of_scope_paths"] = ["README.md"]
    corrupted["pack"]["zero_engine_code"] = code_scope
    n7_attempt = _mapping(corrupted["pack"].get("n7_acquisition"))
    receipt_content = _mapping(n7_attempt.get("receipt_content"))
    receipt_content["generated_at"] = "2026-07-10T00:00:00Z"
    n7_attempt["receipt_content"] = receipt_content
    n7_attempt["receipt_content_hash"] = _hash(receipt_content)
    corrupted["pack"]["n7_acquisition"] = n7_attempt
    n7_operational = _mapping(
        _mapping(corrupted["pack"].get("runtime_metrics")).get("n7_acquisition")
    )
    n7_operational["receipt"] = _reconstruct_n7_receipt_payload(
        receipt_content,
        n7_operational,
    )
    corrupted["pack"]["runtime_metrics"]["n7_acquisition"] = n7_operational
    gap_records = _list_of_mappings(corrupted["gaps"].get("gaps"))
    if gap_records:
        first_witness = _mapping(_mapping(gap_records[0].get("owner_evidence")).get("seam_witness"))
        if first_witness.get("source_path"):
            first_witness["source_path"] = str(root / str(first_witness["source_path"]))
        first_evidence = _mapping(gap_records[0].get("owner_evidence"))
        first_evidence["seam_witness"] = first_witness
        gap_records[0]["owner_evidence"] = first_evidence
    if len(gap_records) > 1:
        second_witness = _mapping(
            _mapping(gap_records[1].get("owner_evidence")).get("seam_witness")
        )
        second_witness["symbol"] = "__gy_n10a_missing_target__"
        second_evidence = _mapping(gap_records[1].get("owner_evidence"))
        second_evidence["seam_witness"] = second_witness
        gap_records[1]["owner_evidence"] = second_evidence
    mutated_gaps = _mapping(corrupted["gaps"])
    mutated_gaps["gaps"] = [_with_content_hash(gap, "gap_content_hash") for gap in gap_records]
    corrupted["gaps"] = _with_content_hash(mutated_gaps, "gap_report_content_hash")
    corrupted["pack"]["gap_report_content_hash"] = corrupted["gaps"]["gap_report_content_hash"]
    _set_cycle_trace_comparison_identity(
        corrupted["cycle_trace"],
        _cycle_trace_plan_from_manifest(corrupted["cycle_trace"]),
    )
    corrupted["cycle_trace"] = _with_content_hash(
        corrupted["cycle_trace"],
        "trace_content_hash",
        excluded_fields=("runtime_metrics",),
    )
    corrupted["pack"]["cycle_trace_content_hash"] = corrupted["cycle_trace"]["trace_content_hash"]
    corrupted["pack"] = _with_content_hash(
        corrupted["pack"],
        "manifest_content_hash",
        excluded_fields=("runtime_metrics",),
    )
    issues = validate_bundle_payloads(
        corrupted,
        root,
        expected_source_freeze=expected_source_freeze,
        source_context=source_context,
    )
    mutation_results: list[dict[str, Any]] = []
    per_mutation_missing: set[str] = set()
    all_issues = list(issues)
    for mutation_id, mutation in _cycle_substrate_corruption_bundles(bundle):
        mutation_issues = validate_bundle_payloads(
            mutation,
            root,
            expected_source_freeze=expected_source_freeze,
            source_context=source_context,
        )
        mutation_codes = sorted(
            {str(issue.get("code")) for issue in mutation_issues if issue.get("code")}
        )
        mutation_results.append({"mutation_id": mutation_id, "detected_codes": mutation_codes})
        expected_mutation_code = _CYCLE_SUBSTRATE_MUTATION_EXPECTED_CODES.get(mutation_id)
        if expected_mutation_code is None:
            per_mutation_missing.add(f"{mutation_id}:mutation_expectation_missing")
        elif expected_mutation_code not in mutation_codes:
            per_mutation_missing.add(f"{mutation_id}:{expected_mutation_code}")
        all_issues.extend(mutation_issues)
    smoke_mutation_results: list[dict[str, Any]] = []
    for mutation_id, mutation in _smoke_terminal_corruption_bundles(bundle):
        mutation_issues = validate_bundle_payloads(
            mutation,
            root,
            expected_source_freeze=expected_source_freeze,
            source_context=source_context,
        )
        mutation_codes = sorted(
            {str(issue.get("code")) for issue in mutation_issues if issue.get("code")}
        )
        smoke_mutation_results.append(
            {"mutation_id": mutation_id, "detected_codes": mutation_codes}
        )
        expected_mutation_code = _SMOKE_TERMINAL_MUTATION_EXPECTED_CODES.get(mutation_id)
        if expected_mutation_code is None:
            per_mutation_missing.add(f"{mutation_id}:mutation_expectation_missing")
        elif expected_mutation_code not in mutation_codes:
            per_mutation_missing.add(f"{mutation_id}:{expected_mutation_code}")
        all_issues.extend(mutation_issues)
    codes = sorted({str(issue.get("code")) for issue in all_issues if issue.get("code")})
    expected = {
        "pack_entry_not_owner_derived",
        "pack_entry_owner_projection_drift",
        "distinctness_lever_overlap",
        "distinctness_outcome_overlap",
        "transport_context_denominator_invalid",
        "smoke_terminal_not_honest",
        "smoke_promotion_verification_boundary_invalid",
        "historical_receipt_rebased_to_moving_head",
        "free_grow_violated_by_code_change",
        "free_grow_violated_by_scope_change",
        "capture_time_content_bound",
        "source_hash_checkout_path_dependent",
        "gap_witness_target_missing",
        "cycle_substrate_registry_payload_invalid",
        "cycle_substrate_registry_owner_rederive_mismatch",
        "cycle_substrate_registry_query_census_mismatch",
        "cycle_substrate_registry_version_id_mismatch",
        "cycle_substrate_lever_registry_binding_mismatch",
        "cycle_substrate_registry_selected_entry_not_query_owner",
        "cycle_substrate_input_content_hash_mismatch",
        "historical_source_pack_content_hash_mismatch",
        "n7_attempt_input_content_hash_mismatch",
        "n7_operational_receipt_duplicate",
        "cycle_generation_fell_back_from_n4_owner",
        "stage_grounding_receipt_drift",
        "stage_world_model_identity_receipt_missing",
    }
    missing = sorted(expected.difference(codes).union(per_mutation_missing))
    if missing:
        issues.append({"code": "corrupt_field_drift_not_detected", "missing": missing})
    return {
        "status": "fail" if not missing else "pass",
        "issues": [{"code": "corrupt_field_drift_detected", "detected": codes}, *issues],
        "cycle_substrate_mutation_results": mutation_results,
        "smoke_terminal_mutation_results": smoke_mutation_results,
        "wall_time_seconds": round(max(0.0, time.monotonic() - started), 6),
    }


def _smoke_terminal_corruption_bundles(
    bundle: Mapping[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    """Build one valid smoke world for each terminal-boundary mutation."""

    terminal_status = copy.deepcopy(bundle)
    terminal_status["cycle_trace"]["execution_status"] = "crashed"
    _rehash_smoke_terminal_mutation(terminal_status)

    promotion_boundary = copy.deepcopy(bundle)
    promotion_boundary["cycle_trace"]["generation_cycle_run"]["promotion_port"]["reason"] = (
        "confidence_ledger_refused:ledger_scope_binding_mismatch"
    )
    _rehash_smoke_terminal_mutation(promotion_boundary)

    return [
        ("terminal_execution_status", terminal_status),
        ("promotion_verification_boundary", promotion_boundary),
    ]


def _rehash_smoke_terminal_mutation(bundle: dict[str, Any]) -> None:
    """Refresh the trace and pack identities downstream of a smoke mutation."""

    _set_cycle_trace_comparison_identity(
        bundle["cycle_trace"],
        _cycle_trace_plan_from_manifest(bundle["cycle_trace"]),
    )
    bundle["cycle_trace"] = _with_content_hash(
        bundle["cycle_trace"],
        "trace_content_hash",
        excluded_fields=("runtime_metrics",),
    )
    bundle["pack"]["cycle_trace_content_hash"] = bundle["cycle_trace"]["trace_content_hash"]
    bundle["pack"] = _with_content_hash(
        bundle["pack"],
        "manifest_content_hash",
        excluded_fields=("runtime_metrics",),
    )


def _cycle_substrate_corruption_bundles(
    bundle: Mapping[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    """Build isolated coherent mutations for each cycle-substrate trust edge."""

    mutations: list[tuple[str, dict[str, Any]]] = []

    query_rewrite = copy.deepcopy(bundle)
    query_pack = query_rewrite["pack"]
    query = query_pack["owner_query_results"]["l2_selected_levers"]
    original_query_id = query["query_id"]
    shaped_query_id = "coordinated_shaped_query"
    owner_query = query_rewrite["census"]["owner_queries"].pop(original_query_id)
    owner_query["query_id"] = shaped_query_id
    owner_query["sql"] += "\n-- coordinated query rewrite"
    owner_query["query_content_hash"] = _hash(
        {
            "sql": owner_query["sql"],
            "parameters": _json_value(owner_query["parameters"]),
        }
    )
    query_rewrite["census"]["owner_queries"][shaped_query_id] = owner_query
    query.update(
        {
            "query_id": shaped_query_id,
            "query_content_hash": owner_query["query_content_hash"],
            "response_content_hash": owner_query["response_content_hash"],
        }
    )
    chosen = query_pack["selected_domain"]
    census_query = query_rewrite["census"]["candidates"][chosen]["l2_scholar_kg"]
    census_query.update(
        {
            "query_id": query["query_id"],
            "query_content_hash": query["query_content_hash"],
            "response_content_hash": query["response_content_hash"],
        }
    )
    query_rewrite["census"] = _with_content_hash(
        query_rewrite["census"],
        "census_content_hash",
        excluded_fields=("runtime_metrics",),
    )
    query_pack["census_content_hash"] = query_rewrite["census"]["census_content_hash"]
    selection = query_pack["components"]["substrate_registry"]["selection_evidence"]
    selection.update(
        {
            "query_id": query["query_id"],
            "query_content_hash": query["query_content_hash"],
            "query_response_content_hash": query["response_content_hash"],
        }
    )
    query_pack["components"]["grounding_reference_coverage"]["owner_query"] = {
        "query_id": query["query_id"],
        "query_content_hash": query["query_content_hash"],
        "response_content_hash": query["response_content_hash"],
    }
    for lever in query_pack["components"]["lever_vocabulary"]["entries"]:
        lever["owner_evidence"].update(
            {
                "query_id": query["query_id"],
                "query_content_hash": query["query_content_hash"],
                "query_response_content_hash": query["response_content_hash"],
            }
        )
        rehashed = _with_content_hash(lever, "entry_content_hash")
        lever.clear()
        lever.update(rehashed)
    _rehash_cycle_substrate_mutation(query_rewrite)
    mutations.append(("coordinated_query_rewrite", query_rewrite))

    forged_owner = copy.deepcopy(bundle)
    forged_pack = forged_owner["pack"]
    registry = SubstrateRegistry.model_validate(
        forged_pack["owner_query_results"]["s0_registry"]["registry_payload"]
    )
    selected = set(forged_pack["components"]["substrate_registry"]["selected_entry_hashes"])
    removable = next(
        entry for entry in registry.entries if entry.entry_content_hash not in selected
    )
    forged_registry = build_substrate_registry(
        (entry for entry in registry.entries if entry != removable),
        producer_ref=registry.producer_ref,
        source_catalog_refs=registry.source_catalog_refs,
    )
    registry_owner = forged_pack["owner_query_results"]["s0_registry"]
    registry_owner.update(
        {
            "registry_payload": forged_registry.model_dump(mode="json"),
            "content_hash": forged_registry.content_hash,
            "substrate_version_id": forged_registry.substrate_version_id,
        }
    )
    registry_component = forged_pack["components"]["substrate_registry"]
    registry_component.update(
        {
            "content_hash": forged_registry.content_hash,
            "substrate_version_id": forged_registry.substrate_version_id,
        }
    )
    forged_pack["components"]["owner_writability"]["s0_registry_content_hash"] = (
        forged_registry.content_hash
    )
    _rehash_cycle_substrate_mutation(forged_owner)
    mutations.append(("coherent_registry_forgery", forged_owner))

    version_rewrite = copy.deepcopy(bundle)
    version_pack = version_rewrite["pack"]
    shaped_version = "substrate_version_ffffffffffffffff"
    version_pack["owner_query_results"]["s0_registry"]["substrate_version_id"] = shaped_version
    version_pack["owner_query_results"]["s0_registry"]["registry_payload"][
        "substrate_version_id"
    ] = shaped_version
    version_pack["components"]["substrate_registry"]["substrate_version_id"] = shaped_version
    _rehash_cycle_substrate_mutation(version_rewrite)
    mutations.append(("registry_version_rewrite", version_rewrite))

    lever_rewrite = copy.deepcopy(bundle)
    lever_pack = lever_rewrite["pack"]
    lever = lever_pack["components"]["lever_vocabulary"]["entries"][0]
    lever["selected_registry_entry_hash"] = "sha256:" + "0" * 64
    rehashed_lever = _with_content_hash(lever, "entry_content_hash")
    lever.clear()
    lever.update(rehashed_lever)
    _rehash_cycle_substrate_mutation(lever_rewrite)
    mutations.append(("lever_registry_binding_rewrite", lever_rewrite))

    alternate_l2 = copy.deepcopy(bundle)
    alternate_pack = alternate_l2["pack"]
    alternate_registry = SubstrateRegistry.model_validate(
        alternate_pack["owner_query_results"]["s0_registry"]["registry_payload"]
    )
    selected_hash = alternate_pack["components"]["substrate_registry"]["selected_entry_hashes"][0]
    other_l2 = next(
        entry
        for entry in alternate_registry.entries
        if entry.layer.value == "L2" and entry.entry_content_hash != selected_hash
    )
    other_source_ref = next(
        ref.split("#", 1)[0]
        for ref in (*other_l2.provenance_refs, *other_l2.authority_refs)
        if ref.startswith("repo://")
    )
    alternate_pack["components"]["substrate_registry"]["selected_entry_hashes"] = [
        other_l2.entry_content_hash
    ]
    alternate_pack["components"]["substrate_registry"]["selection_evidence"][
        "owner_query_source_ref"
    ] = other_source_ref
    alternate_pack["owner_query_results"]["l2_selected_levers"]["owner_query_source_ref"] = (
        other_source_ref
    )
    alternate_chosen = alternate_pack["selected_domain"]
    alternate_l2["census"]["candidates"][alternate_chosen]["l2_scholar_kg"][
        "owner_query_source_ref"
    ] = other_source_ref
    alternate_l2["census"] = _with_content_hash(
        alternate_l2["census"],
        "census_content_hash",
        excluded_fields=("runtime_metrics",),
    )
    alternate_pack["census_content_hash"] = alternate_l2["census"]["census_content_hash"]
    for lever in alternate_pack["components"]["lever_vocabulary"]["entries"]:
        lever["selected_registry_entry_hash"] = other_l2.entry_content_hash
        rehashed = _with_content_hash(lever, "entry_content_hash")
        lever.clear()
        lever.update(rehashed)
    _rehash_cycle_substrate_mutation(alternate_l2)
    mutations.append(("alternate_valid_l2_repoint", alternate_l2))

    return mutations


def _rehash_cycle_substrate_mutation(bundle: dict[str, Any]) -> None:
    """Refresh only hashes downstream of a coherent cycle-substrate mutation."""

    pack = bundle["pack"]
    pack["content_addressing"]["substrate_input_content_hash"] = (
        second_domain_substrate_input_content_hash(pack)
    )
    bundle["pack"] = _with_content_hash(
        pack,
        "manifest_content_hash",
        excluded_fields=("runtime_metrics",),
    )


def write(
    repo_root: Path,
    *,
    expected_source_freeze: str | None = None,
    allow_live_n4_capture: bool = False,
    n4_capture_journal: Path | None = None,
    expected_transition_manifest: Mapping[str, Any] | None = None,
    persist: bool = True,
    candidate_dir: Path | None = None,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> dict[str, Any]:
    """Write byte-stable generated artifacts after owner rederivation."""

    started = time.monotonic()
    root = repo_root.resolve()
    if source_context is not None:
        source_context.require_source_owner_root(root)
        if persist:
            raise ValueError("candidate_source_context_requires_candidate_output")
        workspace = source_context.workspace_root.resolve()
        if n4_capture_journal is not None:
            selected_journal = n4_capture_journal
            if not selected_journal.is_absolute():
                selected_journal = workspace / selected_journal
            try:
                selected_journal = source_context.require_workspace_path(selected_journal)
                local_tmp = source_context.require_workspace_path(workspace / ".tmp")
                selected_journal.relative_to(local_tmp)
            except (ValueError, OSError, RuntimeError) as exc:
                raise ValueError("education_n4_capture_journal_outside_selected_workspace") from exc
            n4_capture_journal = selected_journal
        elif allow_live_n4_capture:
            source_context.require_workspace_path(workspace / ".tmp" / "gy-n10-stage1-n4")
        source_context.require_workspace_path(workspace)
        source_context.require_workspace_path(workspace / "gy-s-composed-wmr-cas")
    git_root = Path(
        subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"], cwd=root, text=True
        ).strip()
    ).resolve()
    if candidate_dir is not None and persist:
        raise ValueError("candidate_dir_conflicts_with_persist")
    candidate_root: Path | None = None
    if candidate_dir is not None:
        if candidate_dir.is_symlink():
            raise ValueError("candidate_dir_symlink")
        candidate_root = candidate_dir.expanduser().resolve()
        if source_context is not None:
            candidate_root = source_context.require_workspace_tree(candidate_root)
        if candidate_root.is_relative_to(git_root):
            raise ValueError("candidate_dir_inside_repository")
        if source_context is not None and not candidate_root.is_relative_to(
            source_context.workspace_root.resolve()
        ):
            raise ValueError("candidate_dir_outside_selected_workspace")
        if candidate_root.exists():
            raise ValueError("candidate_dir_already_exists")
    governed_preimages = {
        relative_path: (root / relative_path).read_bytes()
        if (root / relative_path).is_file()
        else None
        for relative_path in ARTIFACT_OUTPUTS
    }
    _require_n10a_source_scope_clean(root)
    bundle = build_live_bundle(
        root,
        expected_source_freeze=expected_source_freeze,
        allow_live_n4_capture=allow_live_n4_capture,
        n4_capture_journal=n4_capture_journal,
        source_context=source_context,
    )
    try:
        cycle_trace_plan = _cycle_trace_plan_from_manifest(bundle["cycle_trace"])
        bundle["cycle_trace"] = _reconcile_frozen_cycle_trace(
            bundle["cycle_trace"],
            root,
            cycle_trace_plan,
        )
    except ValueError as exc:
        if str(exc) != "gy_cycle_trace_comparison_admission_manifest_drift":
            raise
        return {
            "status": "fail",
            "issues": [{"code": str(exc)}],
            "outputs": declared_outputs(),
            "wall_time_seconds": round(max(0.0, time.monotonic() - started), 6),
        }
    _preserve_frozen_operational_metrics(bundle, root)
    issues = validate_bundle_payloads(
        bundle,
        root,
        expected_source_freeze=expected_source_freeze,
        source_context=source_context,
    )
    if issues:
        return {
            "status": "fail",
            "issues": issues,
            "outputs": declared_outputs(),
            "query_timings_seconds": _mapping(
                bundle["runtime_metrics"].get("query_timings_seconds")
            ),
            "wall_time_seconds": round(max(0.0, time.monotonic() - started), 6),
        }
    artifact_transitions = _prepare_artifact_write_transitions(bundle, root)
    transition_manifest = _artifact_write_transition_manifest(root, artifact_transitions)
    if persist:
        if expected_transition_manifest is None:
            raise ValueError("n10a_expected_transition_manifest_required")
        expected = _parse_artifact_write_transition_manifest(expected_transition_manifest)
        if expected != transition_manifest:
            raise ValueError("n10a_expected_transition_manifest_mismatch")
    by_path = {
        CENSUS_OUTPUT: bundle["census"],
        PACK_OUTPUT: bundle["pack"],
        SMOKE_PROBLEM_OUTPUT: bundle["smoke_problem"],
        CYCLE_TRACE_OUTPUT: bundle["cycle_trace"],
        GAP_REPORT_OUTPUT: bundle["gaps"],
    }
    if persist:
        for relative_path, payload in by_path.items():
            path = root / relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(_canonical_json(payload) + "\n", encoding="utf-8")
    elif candidate_root is not None:
        if source_context is not None:
            candidate_root = source_context.require_workspace_path(candidate_root)
        candidate_root.mkdir(parents=True, exist_ok=False)
        if source_context is not None:
            candidate_root = source_context.require_workspace_tree(candidate_root)
        for relative_path, payload in by_path.items():
            candidate_path = candidate_root / relative_path
            if source_context is not None:
                candidate_path = source_context.require_workspace_path(candidate_path)
            candidate_path.parent.mkdir(parents=True, exist_ok=True)
            if source_context is not None:
                candidate_path = source_context.require_workspace_path(candidate_path)
                source_context.require_workspace_tree(candidate_path.parent)
            data = (_canonical_json(payload) + "\n").encode("utf-8")
            descriptor = os.open(
                candidate_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            try:
                with os.fdopen(descriptor, "wb", closefd=False) as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
            finally:
                os.close(descriptor)
            if source_context is not None:
                source_context.require_workspace_path(candidate_path)
        if source_context is not None:
            source_context.require_workspace_tree(candidate_root)
        for relative_path, preimage in governed_preimages.items():
            governed = root / relative_path
            observed = governed.read_bytes() if governed.is_file() else None
            if observed != preimage:
                raise RuntimeError("candidate_write_changed_governed_target")
    return {
        "status": "pass" if not issues else "fail",
        "issues": issues,
        "outputs": declared_outputs(),
        "artifact_transitions": artifact_transitions,
        "transition_manifest": transition_manifest,
        "write_performed": persist,
        "candidate_write_performed": candidate_root is not None,
        "candidate_dir": str(candidate_root) if candidate_root is not None else None,
        "query_timings_seconds": _mapping(bundle["runtime_metrics"].get("query_timings_seconds")),
        "wall_time_seconds": round(max(0.0, time.monotonic() - started), 6),
    }


def _owner_paths(
    root: Path,
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> dict[str, Path]:
    source_root = (
        source_context.require_source_owner_root(root) if source_context is not None else root
    )
    paths = default_substrate_catalog_paths(
        root,
        source_owner_root=source_root if source_context is not None else None,
    )
    l1_dcat = paths.l1_dcat_path
    l2_skg = source_root / DEFAULT_L2_SCHOLAR_KG_PATH
    missing = [path for path in (l1_dcat, l2_skg) if not path.is_file()]
    if missing:
        raise OwnerDataUnavailableError(
            "canonical owner data is unavailable: " + ", ".join(str(path) for path in missing)
        )
    return {"l1_dcat": l1_dcat, "l2_skg": l2_skg}


def _build_census(
    root: Path,
    paths: Mapping[str, Path],
    query_timings: dict[str, float],
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> dict[str, Any]:
    source_root = (
        source_context.require_source_owner_root(root) if source_context is not None else root
    )
    comparator = _first_vertical_comparator(root)
    l1_rows, l1_query = _l1_candidate_aggregate(paths["l1_dcat"], query_timings)
    l2_rows, l2_query = _l2_candidate_aggregate(paths["l2_skg"], query_timings)
    l2_query["owner_query_source_ref"] = "repo://" + _repo_relative_mounted_evidence_path(
        paths["l2_skg"], source_root
    )
    l2_measure_names, l2_measure_query = _l2_candidate_measure_names(paths["l2_skg"], query_timings)
    registry = (
        _cached_owner_substrate_registry(root.as_posix())
        if source_context is None
        else build_substrate_registry_from_existing_catalogs(
            root,
            source_owner_root=source_root,
        )
    )
    l6_bundle = load_l6_intervention_substrate(
        root,
        source_owner_root=source_root if source_context is not None else None,
    )
    cg3_application_scope = str(GroundingAdmissionLedger.model_fields["application_scope"].default)
    l1_by_var = {str(row["canonical_var"]): row for row in l1_rows}
    l2_by_candidate = {str(row["candidate_id"]): row for row in l2_rows}
    candidates: dict[str, dict[str, Any]] = {}
    for candidate_id, spec in _CANDIDATE_SPECS.items():
        configured = list(spec["l1_canonical_vars"])
        rows = [l1_by_var[name] for name in configured if name in l1_by_var]
        missing = [name for name in configured if name not in l1_by_var]
        l2 = l2_by_candidate[candidate_id]
        top_levers = _list_of_mappings(l2.get("top_levers"))
        exact_measures = set(l2_measure_names.get(candidate_id, ()))
        transport_tokens = tuple(str(token) for token in spec["transport_tokens"])
        transport_vars = sorted(
            str(row["canonical_var"])
            for row in rows
            if str(row["canonical_var"]) in exact_measures
            and any(token in str(row["canonical_var"]) for token in transport_tokens)
        )
        lever_feasibility = _census_lever_feasibility(
            candidate_id=candidate_id,
            top_levers=top_levers,
            registry=registry,
            l6_bundle=l6_bundle,
            cg3_application_scope=cg3_application_scope,
        )
        outcome_overlap = sorted(
            set(configured).intersection(set(comparator["outcome_canonical_vars"]))
        )
        lever_overlap = sorted(
            {
                str(lever.get("cause"))
                for lever in top_levers
                if str(lever.get("cause")) in set(comparator["lever_vocabulary"])
            }
        )
        panel_count = sum(bool(row.get("panel_shape")) for row in rows)
        nonpanel_count = len(rows) - panel_count
        candidates[candidate_id] = {
            "candidate_id": candidate_id,
            "selection_input": {
                "kind": "task_supplied_domain_query_selectors",
                "l1_canonical_vars": configured,
                "l2_prefixes": list(spec["l2_prefixes"]),
                "not_pack_entries": True,
            },
            "l1_dcat": {
                "query_id": l1_query["query_id"],
                "query_content_hash": l1_query["query_content_hash"],
                "response_content_hash": l1_query["response_content_hash"],
                "rows": rows,
                "missing_canonical_vars": missing,
                "panel_variable_count": panel_count,
                "nonpanel_variable_count": nonpanel_count,
                "total_observations": sum(int(row["observations"]) for row in rows),
                "total_datasets": sum(int(row["datasets"]) for row in rows),
            },
            "l2_scholar_kg": {
                "query_id": l2_query["query_id"],
                "query_content_hash": l2_query["query_content_hash"],
                "response_content_hash": l2_query["response_content_hash"],
                "owner_query_source_ref": l2_query["owner_query_source_ref"],
                **l2,
            },
            "lever_feasibility": lever_feasibility,
            "transport_feasibility": {
                "owner": "L1 DCAT plus L2 scholar-KG exact variable query",
                "l2_exact_measure_names": sorted(exact_measures),
                "jointly_measured_transport_canonical_vars": transport_vars,
                "jointly_measured_transport_count": len(transport_vars),
            },
            "distinctness_preflight": {
                "outcome_overlap": outcome_overlap,
                "lever_overlap": lever_overlap,
                "method_family": "non_panel" if nonpanel_count else "panel_only",
                "not_ua_single_unit": all(int(row["geographic_units"]) > 1 for row in rows),
                "transport_covariate_check": {
                    "comparison_status": comparator["transport_comparison_status"],
                    "jointly_measured_transport_canonical_vars": transport_vars,
                    "first_vertical_overlap": sorted(
                        set(transport_vars).intersection(set(comparator["transport_covariates"]))
                    ),
                },
            },
        }
    ranking = _rank_candidates(candidates)
    if not ranking:
        raise OwnerDataUnavailableError("domain-selection census has no candidate rows")
    eligible = [item for item in ranking if bool(item["eligible"])]
    chosen_row = (eligible or ranking)[0]
    chosen = str(chosen_row["candidate_id"])
    all_candidates_ineligible = not bool(eligible)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "artifact_kind": "policy_design_case.gy_n10a.domain_selection_census",
        "rule_version": RULE_VERSION,
        "producer": PRODUCER,
        "query_discipline": {
            "l1": "read_only single aggregate over all candidate canonical vars; parameterized ANY lookup",
            "l2": "read_only single multi-candidate aggregate over canonical owner prefix rows",
            "timing_policy": (
                "E5 timings are retained as operational census metadata, excluded from the "
                "content hash, and preserved by byte-stable rewrites once recorded."
            ),
        },
        "content_hash_excluded_fields": ["runtime_metrics"],
        "runtime_metrics": {
            "query_timings_seconds": dict(sorted(query_timings.items())),
        },
        "owner_paths": {
            "l1_dcat": _repo_relative(paths["l1_dcat"], source_root),
            "l2_scholar_kg": _repo_relative(paths["l2_skg"], source_root),
        },
        "first_vertical_comparator": comparator,
        "owner_queries": {
            l1_query["query_id"]: l1_query,
            l2_query["query_id"]: l2_query,
            l2_measure_query["query_id"]: l2_measure_query,
        },
        "candidates": candidates,
        "decision": {
            "ranking": ranking,
            "chosen_candidate": chosen,
            "selection_rationale": (
                f"{chosen} is the highest-scoring "
                + ("eligible" if not all_candidates_ineligible else "best-available ineligible")
                + " candidate under the measured L1/L2/lever/distinctness census."
            ),
            "all_candidates_ineligible": all_candidates_ineligible,
            "ineligible_candidate_gaps": {
                item["candidate_id"]: item["ineligible_reasons"]
                for item in ranking
                if item["ineligible_reasons"]
            },
        },
    }
    return _with_content_hash(
        payload,
        "census_content_hash",
        excluded_fields=("runtime_metrics",),
    )


def _l1_candidate_aggregate(
    path: Path,
    query_timings: dict[str, float],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    all_vars = sorted(
        {item for spec in _CANDIDATE_SPECS.values() for item in spec["l1_canonical_vars"]}
    )
    sql = """
WITH base AS (
  SELECT
    canonical_var,
    dataset_id,
    country_code,
    COALESCE(year, survey_year) AS period_id,
    condition_json
  FROM ds_observations
  WHERE canonical_var = ANY(?)
),
aggregated AS (
  SELECT
  canonical_var,
  COUNT(*) AS observations,
  COUNT(DISTINCT dataset_id) AS datasets,
  COUNT(DISTINCT country_code)
    FILTER (WHERE country_code IS NOT NULL AND country_code <> '') AS geographic_units,
  COUNT(DISTINCT period_id)
    FILTER (WHERE period_id IS NOT NULL) AS periods,
  MIN(period_id) AS min_period,
  MAX(period_id) AS max_period,
  COUNT(*) FILTER (WHERE country_code IS NULL OR country_code = '') AS no_unit_rows,
  COUNT(*) FILTER (WHERE period_id IS NULL) AS no_period_rows,
  COUNT(DISTINCT json_extract_string(condition_json, '$.unit'))
    FILTER (WHERE json_extract_string(condition_json, '$.unit') IS NOT NULL) AS measurement_unit_values
FROM base
GROUP BY canonical_var
),
longitudinal AS (
  SELECT canonical_var, COUNT(*) AS longitudinal_units
  FROM (
    SELECT canonical_var, country_code
    FROM base
    WHERE country_code IS NOT NULL
      AND country_code <> ''
      AND period_id IS NOT NULL
    GROUP BY canonical_var, country_code
    HAVING COUNT(DISTINCT period_id) >= 4
  )
  GROUP BY canonical_var
)
SELECT aggregated.*, COALESCE(longitudinal.longitudinal_units, 0) AS longitudinal_units
FROM aggregated
LEFT JOIN longitudinal USING (canonical_var)
ORDER BY canonical_var
""".strip()
    rows = _run_query(path, "l1_candidate_aggregate", sql, [all_vars], query_timings)
    normalized: list[dict[str, Any]] = []
    for row in rows["rows"]:
        normalized_row = dict(row)
        normalized_row["panel_shape"] = is_value_panel_shape(
            longitudinal_unit_count=int(normalized_row["longitudinal_units"]),
            period_count=int(normalized_row["periods"]),
        )
        normalized.append(_with_content_hash(normalized_row, "row_content_hash"))
    rows["rows"] = normalized
    rows["response_content_hash"] = _hash(normalized)
    return normalized, rows


def _l2_candidate_aggregate(
    path: Path,
    query_timings: dict[str, float],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    candidate_prefixes = [
        (candidate_id, prefix)
        for candidate_id, spec in _CANDIDATE_SPECS.items()
        for prefix in spec["l2_prefixes"]
    ]
    candidate_ids = [candidate_id for candidate_id, _ in candidate_prefixes]
    prefixes = [prefix for _, prefix in candidate_prefixes]
    parameters = [candidate_ids, prefixes]
    sql = """
WITH candidate_prefixes AS (
  SELECT
    unnest(?::VARCHAR[]) AS candidate_id,
    unnest(?::VARCHAR[]) AS prefix
),
candidate_ids AS (SELECT DISTINCT candidate_id FROM candidate_prefixes),
matched_variables AS (
  SELECT prefix.candidate_id, variable.canonical_name
  FROM candidate_prefixes AS prefix
  JOIN ac_skg_variables AS variable
    ON lower(COALESCE(variable.canonical_name, '')) LIKE prefix.prefix || '%'
),
matched_claims AS (
  SELECT prefix.candidate_id, claim.id, claim.cause, claim.effect
  FROM candidate_prefixes AS prefix
  JOIN ac_causal_claims AS claim
    ON lower(COALESCE(claim.cause, '')) LIKE prefix.prefix || '%'
    OR lower(COALESCE(claim.effect, '')) LIKE prefix.prefix || '%'
),
matched_parameters AS (
  SELECT prefix.candidate_id, parameter.id
  FROM candidate_prefixes AS prefix
  JOIN ac_parameter_estimates AS parameter
    ON lower(COALESCE(parameter.variable_name, '')) LIKE prefix.prefix || '%'
),
matched_edges AS (
  SELECT prefix.candidate_id, edge.edge_id
  FROM candidate_prefixes AS prefix
  JOIN ac_skg_edges AS edge
    ON lower(COALESCE(edge.src, '')) LIKE prefix.prefix || '%'
    OR lower(COALESCE(edge.dst, '')) LIKE prefix.prefix || '%'
),
variable_counts AS (
  SELECT candidate_id, COUNT(DISTINCT canonical_name) AS variable_count
  FROM matched_variables
  GROUP BY candidate_id
),
claim_counts AS (
  SELECT candidate_id, COUNT(DISTINCT id) AS causal_claim_count,
         COUNT(DISTINCT cause) AS lever_cause_count
  FROM matched_claims
  GROUP BY candidate_id
),
parameter_counts AS (
  SELECT candidate_id, COUNT(DISTINCT id) AS parameter_estimate_count
  FROM matched_parameters
  GROUP BY candidate_id
),
edge_counts AS (
  SELECT candidate_id, COUNT(DISTINCT edge_id) AS edge_count
  FROM matched_edges
  GROUP BY candidate_id
),
transport_counts AS (
  SELECT edge.candidate_id, COUNT(DISTINCT score.transport_id) AS transport_score_count
  FROM matched_edges AS edge
  JOIN ac_skg_transport_scores AS score ON score.edge_id = edge.edge_id
  GROUP BY edge.candidate_id
),
lever_groups AS (
  SELECT prefix.candidate_id, claim.cause, claim.effect,
         COUNT(DISTINCT claim.id) AS claim_count,
         list_sort(list(DISTINCT claim.id)) AS claim_ids
  FROM candidate_prefixes AS prefix
  JOIN ac_causal_claims AS claim
    ON lower(COALESCE(claim.cause, '')) LIKE prefix.prefix || '%'
   AND lower(COALESCE(claim.effect, '')) LIKE prefix.prefix || '%'
  WHERE lower(COALESCE(claim.cause, '')) <> lower(COALESCE(claim.effect, ''))
  GROUP BY prefix.candidate_id, claim.cause, claim.effect
),
ranked_levers AS (
  SELECT *, ROW_NUMBER() OVER (
    PARTITION BY candidate_id ORDER BY claim_count DESC, cause, effect
  ) AS lever_rank
  FROM lever_groups
)
SELECT
  candidate.candidate_id,
  COALESCE(variable_count, 0) AS variable_count,
  COALESCE(causal_claim_count, 0) AS causal_claim_count,
  COALESCE(lever_cause_count, 0) AS lever_cause_count,
  COALESCE(parameter_estimate_count, 0) AS parameter_estimate_count,
  COALESCE(edge_count, 0) AS edge_count,
  COALESCE(transport_score_count, 0) AS transport_score_count,
  lever_rank,
  cause,
  effect,
  claim_count,
  claim_ids
FROM candidate_ids AS candidate
LEFT JOIN variable_counts USING(candidate_id)
LEFT JOIN claim_counts USING(candidate_id)
LEFT JOIN parameter_counts USING(candidate_id)
LEFT JOIN edge_counts USING(candidate_id)
LEFT JOIN transport_counts USING(candidate_id)
LEFT JOIN ranked_levers USING(candidate_id)
WHERE lever_rank <= 4 OR lever_rank IS NULL
ORDER BY candidate.candidate_id, lever_rank
""".strip()
    query = _run_query(path, "l2_candidate_aggregate", sql, parameters, query_timings)
    grouped: dict[str, dict[str, Any]] = {}
    for row in query["rows"]:
        candidate_id = str(row["candidate_id"])
        group = grouped.setdefault(
            candidate_id,
            {
                "candidate_id": candidate_id,
                "variable_count": int(row["variable_count"]),
                "causal_claim_count": int(row["causal_claim_count"]),
                "lever_cause_count": int(row["lever_cause_count"]),
                "parameter_estimate_count": int(row["parameter_estimate_count"]),
                "edge_count": int(row["edge_count"]),
                "transport_score_count": int(row["transport_score_count"]),
                "top_levers": [],
            },
        )
        if row.get("cause"):
            lever = _with_content_hash(
                {
                    "lever_rank": int(row["lever_rank"]),
                    "cause": str(row["cause"]),
                    "effect": str(row["effect"]),
                    "claim_count": int(row["claim_count"]),
                    "claim_ids": sorted(str(item) for item in row.get("claim_ids") or []),
                },
                "row_content_hash",
            )
            group["top_levers"].append(lever)
    normalized = [grouped[candidate_id] for candidate_id in sorted(grouped)]
    for row in normalized:
        row["top_levers"] = sorted(row["top_levers"], key=lambda item: item["lever_rank"])
        row["row_content_hash"] = _hash(row)
    query["rows"] = normalized
    query["response_content_hash"] = _hash(normalized)
    return normalized, query


def _l2_candidate_measure_names(
    path: Path,
    query_timings: dict[str, float],
) -> tuple[dict[str, tuple[str, ...]], dict[str, Any]]:
    """Measure exact L1/L2 domain-variable overlap in one read-only query."""

    requested: dict[str, list[tuple[str, str]]] = {}
    all_names: set[str] = set()
    for candidate_id, spec in _CANDIDATE_SPECS.items():
        pairs = [
            (canonical_var, f"{prefix}{canonical_var}")
            for canonical_var in spec["l1_canonical_vars"]
            for prefix in spec["l2_prefixes"]
        ]
        requested[candidate_id] = pairs
        all_names.update(name for _, name in pairs)
    sql = """
SELECT canonical_name
FROM ac_skg_variables
WHERE canonical_name = ANY(?)
ORDER BY canonical_name
""".strip()
    query = _run_query(
        path,
        "l2_candidate_exact_measure_names",
        sql,
        [sorted(all_names)],
        query_timings,
    )
    observed_names = {str(row["canonical_name"]) for row in query["rows"]}
    matches = [
        {
            "candidate_id": candidate_id,
            "canonical_var": canonical_var,
            "canonical_name": canonical_name,
        }
        for candidate_id, pairs in sorted(requested.items())
        for canonical_var, canonical_name in pairs
        if canonical_name in observed_names
    ]
    query["rows"] = matches
    query["response_content_hash"] = _hash(matches)
    by_candidate: dict[str, tuple[str, ...]] = {}
    for candidate_id in _CANDIDATE_SPECS:
        by_candidate[candidate_id] = tuple(
            sorted(
                {
                    str(row["canonical_var"])
                    for row in matches
                    if row["candidate_id"] == candidate_id
                }
            )
        )
    return by_candidate, query


def _rank_candidates(candidates: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    def l1_metric(candidate: Mapping[str, Any], key: str) -> float:
        return float(_mapping(candidate.get("l1_dcat")).get(key, 0))

    def l2_metric(candidate: Mapping[str, Any], key: str) -> float:
        return float(_mapping(candidate.get("l2_scholar_kg")).get(key, 0))

    observation_max = max(
        math.log1p(l1_metric(item, "total_observations")) for item in candidates.values()
    )
    dataset_max = max(math.log1p(l1_metric(item, "total_datasets")) for item in candidates.values())
    nonpanel_max = max(l1_metric(item, "nonpanel_variable_count") for item in candidates.values())
    l2_keys = ("causal_claim_count", "parameter_estimate_count", "transport_score_count")
    l2_max = {
        key: max(math.log1p(l2_metric(item, key)) for item in candidates.values())
        for key in l2_keys
    }
    lever_max = max(
        math.log1p(l2_metric(item, "lever_cause_count")) for item in candidates.values()
    )
    ranking: list[dict[str, Any]] = []
    for candidate_id, candidate in candidates.items():
        l1 = _mapping(candidate.get("l1_dcat"))
        l2 = _mapping(candidate.get("l2_scholar_kg"))
        preflight = _mapping(candidate.get("distinctness_preflight"))
        lever_feasibility = _mapping(candidate.get("lever_feasibility"))
        transport_feasibility = _mapping(candidate.get("transport_feasibility"))
        l1_score = (
            0.50 * _normalized_log(l1.get("total_observations"), observation_max)
            + 0.30 * _normalized_log(l1.get("total_datasets"), dataset_max)
            + 0.20 * _normalized_linear(l1.get("nonpanel_variable_count"), nonpanel_max)
        )
        l2_score = sum(_normalized_log(l2.get(key), l2_max[key]) for key in l2_keys) / len(l2_keys)
        lever_abundance_score = _normalized_log(l2.get("lever_cause_count"), lever_max)
        writable_attempts = _list_of_mappings(lever_feasibility.get("l6_writability_attempts"))
        writable_count = int(lever_feasibility.get("l6_positive_writable_count", 0))
        runtime_lever_score = writable_count / max(1, len(writable_attempts))
        lever_score = 0.5 * lever_abundance_score + 0.5 * runtime_lever_score
        transport_score = float(
            int(transport_feasibility.get("jointly_measured_transport_count", 0)) > 0
        )
        transport_comparison = _mapping(preflight.get("transport_covariate_check"))
        distinctness_score = float(
            not _list_of_strings(preflight.get("outcome_overlap"))
            and not _list_of_strings(preflight.get("lever_overlap"))
            and transport_comparison.get("comparison_status")
            == "evaluated_measured_first_vertical_context"
            and not _list_of_strings(transport_comparison.get("first_vertical_overlap"))
        )
        ineligible_reasons: list[str] = []
        if int(l1.get("nonpanel_variable_count", 0)) == 0:
            ineligible_reasons.append("nonpanel_method_family_absent")
        if _list_of_strings(preflight.get("outcome_overlap")):
            ineligible_reasons.append("first_vertical_outcome_overlap")
        if _list_of_strings(preflight.get("lever_overlap")):
            ineligible_reasons.append("first_vertical_lever_overlap")
        if not bool(preflight.get("not_ua_single_unit")):
            ineligible_reasons.append("insufficient_multi_unit_coverage")
        if int(transport_feasibility.get("jointly_measured_transport_count", 0)) == 0:
            ineligible_reasons.append("domain_transport_covariate_not_jointly_measured")
        if int(l2.get("lever_cause_count", 0)) == 0:
            ineligible_reasons.append("owner_derived_lever_vocabulary_empty")
        eligible = not ineligible_reasons
        score = (
            0.40 * l1_score
            + 0.25 * l2_score
            + 0.15 * lever_score
            + 0.10 * transport_score
            + 0.10 * distinctness_score
        )
        ranking.append(
            {
                "candidate_id": candidate_id,
                "eligible": eligible,
                "score": round(score, 6),
                "score_components": {
                    "l1_outcome_coverage": round(l1_score, 6),
                    "l2_grounding_coverage": round(l2_score, 6),
                    "lever_vocabulary": round(lever_score, 6),
                    "transport_measurement": round(transport_score, 6),
                    "distinctness_preflight": round(distinctness_score, 6),
                },
                "ineligible_reasons": ineligible_reasons,
            }
        )
    return sorted(
        ranking, key=lambda item: (not item["eligible"], -item["score"], item["candidate_id"])
    )


def _build_selected_domain_facts(
    root: Path,
    paths: Mapping[str, Path],
    census: Mapping[str, Any],
    query_timings: dict[str, float],
    *,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> dict[str, Any]:
    source_root = (
        source_context.require_source_owner_root(root) if source_context is not None else root
    )
    chosen = str(_mapping(census.get("decision")).get("chosen_candidate"))
    candidate = _mapping(_mapping(census.get("candidates")).get(chosen))
    l1_rows = _list_of_mappings(_mapping(candidate.get("l1_dcat")).get("rows"))
    l2 = _mapping(candidate.get("l2_scholar_kg"))
    outcome_rows = _select_specific_outcomes(l1_rows)
    exact_l2_names, l2_exact_query = _l2_exact_names(
        paths["l2_skg"],
        [
            f"{prefix}{row['canonical_var']}"
            for row in l1_rows
            for prefix in _CANDIDATE_SPECS[chosen]["l2_prefixes"]
        ],
        query_timings,
    )
    covariate_rows = _select_covariates(
        l1_rows,
        outcome_rows,
        exact_l2_names,
        candidate_id=chosen,
    )
    selected_vars = sorted({str(row["canonical_var"]) for row in [*outcome_rows, *covariate_rows]})
    l1_details, l1_detail_query = _l1_entry_details(paths["l1_dcat"], selected_vars, query_timings)
    detail_by_var = {str(row["canonical_var"]): row for row in l1_details}
    missing_details = sorted(set(selected_vars).difference(detail_by_var))
    if missing_details:
        raise OwnerDataUnavailableError(
            "selected L1 detail rows missing: " + ", ".join(missing_details)
        )
    profiles, profile_query = _l1_context_profiles(
        paths["l1_dcat"],
        [str(row["canonical_var"]) for row in covariate_rows],
        query_timings,
    )
    profile_source_context, profile_target_context = _select_context_pair(profiles)
    registry = (
        _cached_owner_substrate_registry(root.as_posix())
        if source_context is None
        else build_substrate_registry_from_existing_catalogs(
            root,
            source_owner_root=source_root,
        )
    )
    l2_query_source_ref = "repo://" + _repo_relative_mounted_evidence_path(
        paths["l2_skg"], source_root
    )
    selected_l2_query_entries = [
        entry
        for entry in registry.entries
        if entry.layer.value == "L2"
        and any(
            ref.split("#", 1)[0] == l2_query_source_ref
            for ref in (*entry.provenance_refs, *entry.authority_refs)
        )
    ]
    if len(selected_l2_query_entries) != 1:
        raise OwnerDataUnavailableError(
            "S0 registry must have exactly one L2 entry resolving the selected query source"
        )
    l6_bundle = load_l6_intervention_substrate(
        root,
        source_owner_root=source_root if source_context is not None else None,
    )
    levers = _list_of_mappings(l2.get("top_levers"))
    if not levers:
        raise OwnerDataUnavailableError("chosen domain has no L2 owner-derived candidate levers")
    writability_attempts = _resolve_l6_writability(l6_bundle, levers)
    l6_entries = [
        {
            "source_id": entry.source_id,
            "family_id": entry.family_id,
            "entry_content_hash": entry.entry_content_hash,
        }
        for entry in registry.entries
        if entry.layer.value == "L6"
    ]
    education_entries = [
        {
            "source_id": entry.source_id,
            "family_id": entry.family_id,
            "layer": entry.layer.value,
            "entry_content_hash": entry.entry_content_hash,
        }
        for entry in registry.entries
        if "education" in entry.source_id.lower() or "education" in entry.family_id.lower()
    ]
    return {
        "chosen_candidate": chosen,
        "outcome_rows": outcome_rows,
        "covariate_rows": covariate_rows,
        "l1_details": detail_by_var,
        "l1_detail_query": l1_detail_query,
        "l2_exact_names": exact_l2_names,
        "l2_exact_query": l2_exact_query,
        "l2_levers": levers,
        "l1_context_profiles": profiles,
        "l1_context_query": profile_query,
        "source_context": profile_source_context,
        "target_context": profile_target_context,
        "s0_registry": {
            "content_hash": registry.content_hash,
            "substrate_version_id": registry.substrate_version_id,
            "registry_payload": registry.model_dump(mode="json"),
            "selected_l2_query_entry_hashes": sorted(
                entry.entry_content_hash for entry in selected_l2_query_entries
            ),
            "selection_evidence": {
                "owner_query_source_ref": l2_query_source_ref,
                "selection_rule": (
                    "registry entry provenance or authority resolves the owner query source"
                ),
            },
            "education_relevant_entries": education_entries,
            "l6_entries": l6_entries,
        },
        "l6_owner": {
            "bundle_content_hash": l6_bundle.content_hash,
            "source_refs": dict(sorted(l6_bundle.source_refs.items())),
            "source_content_hashes": dict(sorted(l6_bundle.source_content_hashes.items())),
            "writability_attempts": writability_attempts,
        },
    }


def _select_specific_outcomes(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    specific = [
        dict(row)
        for row in rows
        if not str(row.get("canonical_var", "")).endswith("_outcomes")
        and "spending" not in str(row.get("canonical_var", ""))
    ]
    panels = sorted(
        (row for row in specific if bool(row.get("panel_shape"))),
        key=lambda row: (-int(row["observations"]), str(row["canonical_var"])),
    )[:2]
    nonpanels = sorted(
        (row for row in specific if not bool(row.get("panel_shape"))),
        key=lambda row: (-int(row["observations"]), str(row["canonical_var"])),
    )[:1]
    if len(panels) < 2 or not nonpanels:
        raise OwnerDataUnavailableError(
            "selected domain lacks required panel and non-panel outcome evidence"
        )
    return [*panels, *nonpanels]


def _select_covariates(
    rows: Sequence[Mapping[str, Any]],
    outcome_rows: Sequence[Mapping[str, Any]],
    exact_l2_names: set[str],
    *,
    candidate_id: str,
) -> list[dict[str, Any]]:
    """Select measured domain transport covariates from census query selectors."""

    outcome_vars = {str(row["canonical_var"]) for row in outcome_rows}
    spec = _CANDIDATE_SPECS[candidate_id]
    prefixes = tuple(str(prefix) for prefix in spec["l2_prefixes"])
    tokens = tuple(str(token) for token in spec["transport_tokens"])
    covariates = [
        dict(row)
        for row in rows
        if str(row.get("canonical_var")) not in outcome_vars
        and any(token in str(row.get("canonical_var", "")) for token in tokens)
        and any(f"{prefix}{row['canonical_var']}" in exact_l2_names for prefix in prefixes)
    ]
    if not covariates:
        raise OwnerDataUnavailableError(
            "no L1/L2 jointly measured domain transport covariate for " + candidate_id
        )
    return sorted(covariates, key=lambda row: str(row["canonical_var"]))


def _l2_exact_names(
    path: Path,
    names: Sequence[str],
    query_timings: dict[str, float],
) -> tuple[set[str], dict[str, Any]]:
    sql = """
SELECT canonical_name
FROM ac_skg_variables
WHERE canonical_name = ANY(?)
ORDER BY canonical_name
""".strip()
    query = _run_query(path, "l2_exact_domain_measure_names", sql, [sorted(names)], query_timings)
    result = {str(row["canonical_name"]) for row in query["rows"]}
    return result, query


def _l1_entry_details(
    path: Path,
    canonical_vars: Sequence[str],
    query_timings: dict[str, float],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    sql = """
SELECT
  canonical_var,
  COUNT(*) AS observations,
  COUNT(DISTINCT dataset_id) AS datasets,
  list_sort(list(DISTINCT dataset_id)) AS dataset_ids,
  COUNT(DISTINCT country_code)
    FILTER (WHERE country_code IS NOT NULL AND country_code <> '') AS geographic_units,
  COUNT(DISTINCT COALESCE(year, survey_year))
    FILTER (WHERE COALESCE(year, survey_year) IS NOT NULL) AS periods,
  MIN(COALESCE(year, survey_year)) AS min_period,
  MAX(COALESCE(year, survey_year)) AS max_period,
  COUNT(*) FILTER (WHERE country_code IS NULL OR country_code = '') AS no_unit_rows,
  COUNT(*) FILTER (WHERE COALESCE(year, survey_year) IS NULL) AS no_period_rows
FROM ds_observations
WHERE canonical_var = ANY(?)
GROUP BY canonical_var
ORDER BY canonical_var
""".strip()
    query = _run_query(
        path, "l1_selected_entry_details", sql, [sorted(canonical_vars)], query_timings
    )
    normalized = [_with_content_hash(row, "row_content_hash") for row in query["rows"]]
    query["rows"] = normalized
    query["response_content_hash"] = _hash(normalized)
    return normalized, query


def _l1_context_profiles(
    path: Path,
    covariates: Sequence[str],
    query_timings: dict[str, float],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    sql = """
SELECT
  country_code,
  canonical_var,
  COUNT(*) AS observations,
  COUNT(DISTINCT COALESCE(year, survey_year)) AS periods,
  MIN(COALESCE(year, survey_year)) AS min_period,
  MAX(COALESCE(year, survey_year)) AS max_period,
  AVG(value) AS mean_value
FROM ds_observations
WHERE canonical_var = ANY(?)
  AND country_code IS NOT NULL
  AND country_code <> ''
GROUP BY country_code, canonical_var
ORDER BY country_code, canonical_var
""".strip()
    query = _run_query(
        path, "l1_selected_context_profiles", sql, [sorted(covariates)], query_timings
    )
    normalized = [_with_content_hash(row, "row_content_hash") for row in query["rows"]]
    query["rows"] = normalized
    query["response_content_hash"] = _hash(normalized)
    return normalized, query


def _select_context_pair(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    by_country: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_country[str(row["country_code"])].append(dict(row))
    candidates = [
        {
            "country_code": country_code,
            "covariates": sorted(country_rows, key=lambda item: str(item["canonical_var"])),
            "coverage_count": len(country_rows),
            "observation_count": sum(int(item["observations"]) for item in country_rows),
        }
        for country_code, country_rows in by_country.items()
    ]
    ranked = sorted(
        candidates,
        key=lambda item: (
            -item["coverage_count"],
            -item["observation_count"],
            item["country_code"],
        ),
    )
    if len(ranked) < 2:
        raise OwnerDataUnavailableError(
            "fewer than two measured country contexts for transport profile"
        )
    return (
        _with_content_hash({"role": "source_candidate", **ranked[0]}, "profile_content_hash"),
        _with_content_hash({"role": "target_candidate", **ranked[1]}, "profile_content_hash"),
    )


def _resolve_l6_writability(
    bundle: Any, levers: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    attempts: list[dict[str, Any]] = []
    for lever in levers:
        instrument = str(lever["cause"])
        try:
            resolved = resolve_intervention_lever(
                bundle,
                operator_kind=instrument,
                parameter_value=0,
            )
        except InterventionSubstrateError as exc:
            attempts.append(
                _with_content_hash(
                    {
                        "instrument": instrument,
                        "status": "not_owner_writable",
                        "reason_code": exc.code,
                        "owner_bundle_content_hash": bundle.content_hash,
                    },
                    "attempt_content_hash",
                )
            )
            continue
        attempts.append(
            _with_content_hash(
                {
                    "instrument": instrument,
                    "status": "owner_writable",
                    "target_world_slots": list(resolved.target_world_slots),
                    "owner_resolution_hash": resolved.content_hash,
                    "owner_bundle_content_hash": bundle.content_hash,
                },
                "attempt_content_hash",
            )
        )
    return attempts


def _census_lever_feasibility(
    *,
    candidate_id: str,
    top_levers: Sequence[Mapping[str, Any]],
    registry: Any,
    l6_bundle: Any,
    cg3_application_scope: str,
) -> dict[str, Any]:
    """Measure S0/L6/CG3 free-grow feasibility without adding a registry entry."""

    prefixes = tuple(
        str(prefix).removesuffix(".") for prefix in _CANDIDATE_SPECS[candidate_id]["l2_prefixes"]
    )
    matching_s0_entries = [
        {
            "source_id": entry.source_id,
            "family_id": entry.family_id,
            "layer": entry.layer.value,
            "entry_content_hash": entry.entry_content_hash,
        }
        for entry in registry.entries
        if any(
            prefix in entry.source_id.lower() or prefix in entry.family_id.lower()
            for prefix in prefixes
        )
    ]
    attempts = _resolve_l6_writability(l6_bundle, top_levers)
    positive_count = sum(item.get("status") == "owner_writable" for item in attempts)
    return {
        "s0_registry_content_hash": registry.content_hash,
        "s0_matching_entry_count": len(matching_s0_entries),
        "s0_matching_entries": matching_s0_entries,
        "l6_bundle_content_hash": l6_bundle.content_hash,
        "l6_writability_attempts": attempts,
        "l6_positive_writable_count": positive_count,
        "cg3_application_scope": cg3_application_scope,
        "durable_s0_registration_available": False,
        "durable_registration_reason": (
            "cg3_shadow_only_and_no_live_second_domain_s0_writer"
            if "shadow_until_live" in cg3_application_scope
            else "live_s0_writer_status_not_owner_proven"
        ),
    }


def _preferred_lever(levers: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Choose one already-owner-derived lever deterministically for live probes."""

    if not levers:
        raise OwnerDataUnavailableError("chosen domain has no L2 owner-derived candidate levers")
    return next(
        (dict(item) for item in levers if "outcomes" in str(item.get("effect", ""))),
        dict(levers[0]),
    )


def _n7_capture_now() -> datetime:
    """Return the actual UTC capture time for one live N7 owner call."""

    return datetime.now(UTC)


def _n7_attempt_input_content_hash(facts: Mapping[str, Any]) -> str:
    """Bind one N7 owner receipt to the inputs that selected its live attempt."""

    selected = _preferred_lever(_list_of_mappings(facts.get("l2_levers")))
    outcome = _list_of_mappings(facts.get("outcome_rows"))[0]
    registry = _mapping(facts.get("s0_registry"))
    return _n7_attempt_input_binding_hash(
        attempted_variable=selected.get("cause"),
        source_l2_row_content_hash=selected.get("row_content_hash"),
        owner_l2_effect=selected.get("effect"),
        outcome_min_period=outcome.get("min_period"),
        outcome_max_period=outcome.get("max_period"),
        substrate_registry_content_hash=registry.get("content_hash"),
        substrate_version_id=registry.get("substrate_version_id"),
        effective_owner_config=_n7_effective_owner_config(),
    )


def _n7_attempt_input_binding_hash(
    *,
    attempted_variable: Any,
    source_l2_row_content_hash: Any,
    owner_l2_effect: Any,
    outcome_min_period: Any,
    outcome_max_period: Any,
    substrate_registry_content_hash: Any,
    substrate_version_id: Any,
    effective_owner_config: Mapping[str, Any],
) -> str:
    """Hash the exact owner inputs that select one cached N7 attempt."""

    return _hash(
        {
            "attempted_variable": attempted_variable,
            "attempt_source_l2_row_content_hash": source_l2_row_content_hash,
            "owner_l2_effect": owner_l2_effect,
            "observation_window": {
                "min_period": outcome_min_period,
                "max_period": outcome_max_period,
            },
            "substrate_registry_content_hash": substrate_registry_content_hash,
            "substrate_version_id": substrate_version_id,
            "effective_owner_config": dict(effective_owner_config),
        }
    )


def _n7_effective_owner_config() -> dict[str, Any]:
    """Resolve the canonical Fabric retrieval limits that produced the receipt."""

    from polisyos.core.contracts.control import DataResolveRequest
    from polisyos.fabric.retrieval.explore_lane import ExploreLaneLimits

    limits = ExploreLaneLimits()
    return {
        "receipt_proof_head_commit": N10A_PROOF_HEAD_COMMIT,
        "owner_gateway": "runtime.quality.acquisition_planner.RealAcquisitionOwnerGateway",
        "owner_endpoint": "RetrievalService.resolve",
        "request_mode": "hybrid",
        "allow_explore_fallback": bool(
            DataResolveRequest.model_fields["allow_explore_fallback"].default
        ),
        "explore_limits": {
            "max_sources_per_query": limits.max_sources_per_query,
            "max_discovery_calls_per_source": limits.max_discovery_calls_per_source,
            "max_candidates_total": limits.max_candidates_total,
            "time_budget_ms": limits.time_budget_ms,
            "cost_budget_usd": limits.cost_budget_usd,
        },
        "feature_flag_environment": dict(_CONTROLLED_N7_PROJECTION_ENV),
    }


def _n7_attempt_input_content_hash_from_pack(pack: Mapping[str, Any]) -> str:
    """Recompute the N7 E1 cache key from owner-derived pack projections."""

    attempt = _mapping(pack.get("n7_acquisition"))
    components = _mapping(pack.get("components"))
    instrument = str(attempt.get("attempted_variable") or "")
    levers = [
        lever
        for lever in _list_of_mappings(_mapping(components.get("lever_vocabulary")).get("entries"))
        if str(lever.get("instrument") or "") == instrument
    ]
    outcomes = _list_of_mappings(_mapping(components.get("outcomes")).get("entries"))
    if len(levers) != 1 or not outcomes:
        raise ValueError("n7_attempt_input_owner_projection_unresolved")
    lever = levers[0]
    lever_evidence = _mapping(lever.get("owner_evidence"))
    if lever_evidence.get("source_row_content_hash") != attempt.get(
        "attempt_source_l2_row_content_hash"
    ):
        raise ValueError("n7_attempt_input_lever_evidence_mismatch")
    outcome = outcomes[0]
    registry = _mapping(components.get("substrate_registry"))
    effective_owner_config = _mapping(attempt.get("attempt_effective_owner_config"))
    if effective_owner_config != _n7_effective_owner_config():
        raise ValueError("n7_attempt_effective_owner_config_mismatch")
    return _n7_attempt_input_binding_hash(
        attempted_variable=instrument,
        source_l2_row_content_hash=lever_evidence.get("source_row_content_hash"),
        owner_l2_effect=lever.get("target_concept"),
        outcome_min_period=outcome.get("min_period"),
        outcome_max_period=outcome.get("max_period"),
        substrate_registry_content_hash=registry.get("content_hash"),
        substrate_version_id=registry.get("substrate_version_id"),
        effective_owner_config=effective_owner_config,
    )


def _load_historical_n7_attempt(
    root: Path,
    facts: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Reuse the immutable proof-head N7 owner receipt when current inputs match."""

    try:
        frozen_pack = _historical_n10a_pack_payload(root)
    except RuntimeError:
        return None
    attempt = copy.deepcopy(_mapping(frozen_pack.get("n7_acquisition")))
    historical_operational = copy.deepcopy(
        _mapping(_mapping(frozen_pack.get("runtime_metrics")).get("n7_acquisition"))
    )
    historical_receipt_payload = _mapping(historical_operational.get("receipt"))
    if not historical_receipt_payload:
        return None
    operational = _n7_operational_metadata(historical_receipt_payload)
    selected = _preferred_lever(_list_of_mappings(facts.get("l2_levers")))
    expected_input_hash = _n7_attempt_input_content_hash(facts)
    if attempt.get("attempted_variable") != selected.get("cause") or attempt.get(
        "attempt_source_l2_row_content_hash"
    ) != selected.get("row_content_hash"):
        return None
    receipt_content = _mapping(attempt.get("receipt_content"))
    receipt_request = _mapping(receipt_content.get("acquisition_request"))
    if receipt_request.get("attempt_input_content_hash") != expected_input_hash:
        return None
    compiled_specs = _list_of_mappings(receipt_content.get("compiled_requirement_specs"))
    expected_world_ref = "s0://substrate-registry/" + str(
        _mapping(facts.get("s0_registry")).get("substrate_version_id")
    )
    compute_economics = _mapping(receipt_content.get("compute_economics"))
    if (
        len(compiled_specs) != 1
        or compiled_specs[0].get("required_data_families") != [selected.get("cause")]
        or compiled_specs[0].get("concept_spine_refs")
        != [f"skg:{selected.get('row_content_hash')}"]
        or compute_economics.get("cached_world_ref_reused") != expected_world_ref
    ):
        return None
    attempt["attempt_input_content_hash"] = expected_input_hash
    attempt["attempt_effective_owner_config"] = _n7_effective_owner_config()
    attempt.pop("gap_refs", None)
    validation_issues: list[dict[str, Any]] = []
    _validate_n7_receipt_evidence(attempt, operational, validation_issues)
    if validation_issues:
        return None
    attempt["runtime_metrics"] = operational
    return attempt


def _run_n7_live_attempt(root: Path, facts: Mapping[str, Any]) -> dict[str, Any]:
    """Run one real-owner N7 attempt and retain its journal-first receipt.

    The receipt is evidence about the existing N7 seam, not an authority source
    for a pack entry. In particular, an N7 registration must still rederive its
    fields from a measured owner response before it can reach S0/L6.
    """

    selected = _preferred_lever(_list_of_mappings(facts.get("l2_levers")))
    instrument = str(selected["cause"])
    outcome = _list_of_mappings(facts.get("outcome_rows"))[0]
    attempt_input_content_hash = _n7_attempt_input_content_hash(facts)
    requirement_id = f"data-requirement:gy-n10a:{_identifier(instrument)}"
    spec = DataRequirementSpec(
        requirement_id=requirement_id,
        claim_id=f"claim:gy-n10a:{_identifier(instrument)}",
        claim_family="education_intervention",
        claim_type="causal_intervention",
        claim_use="grounding_acquisition_probe",
        required_data_families=(instrument,),
        scope=DataRequirementScope(
            population="learners",
            geography="cross_country",
            time=f"{outcome['min_period']}-{outcome['max_period']}",
            time_role="observation_time",
        ),
        recency_horizon="P90D",
        lineage_strictness="strict",
        quality_minima=DataQualityMinimums(min_quality_score=0.8, min_completeness=0.95),
        missingness_tolerance=0.02,
        transformation_tolerance="none",
        admissibility_predicates=("source_family_matches_compiled_requirement",),
        mandatory_facets=("source_contract_ref", "lineage_refs"),
        concept_spine_refs=(f"skg:{selected['row_content_hash']}",),
        authority_profile_refs=("authority_profile.research",),
        source_requirement_refs=(f"l2:{selected['row_content_hash']}",),
        metadata={
            "attempt_kind": "gy_n10a_one_live_variable_probe",
            "owner_l2_cause": instrument,
            "owner_l2_effect": str(selected["effect"]),
        },
    )
    world = AcquisitionWorldSnapshot(
        world_ref=(
            "s0://substrate-registry/"
            + str(_mapping(facts.get("s0_registry")).get("substrate_version_id"))
        ),
        known_slots=(instrument,),
        dependency_index={instrument: ("design:gy-n10a-education-acquisition",)},
        design_revalidation_stages={
            "design:gy-n10a-education-acquisition": ("grounding", "value_set")
        },
        substrate_registry=_mapping(_mapping(facts.get("s0_registry")).get("registry_payload")),
        world_model_record_ref="world-model:gy-n10a-education-acquisition",
    )
    capture_time = _n7_capture_now()
    receipt = run_acquisition_closed_loop(
        run_id="gy-n10a-education-one-variable-n7",
        acquisition_request={
            "request_kind": "owner_grounding_evidence",
            "driver": "gy_n10a_free_grow_probe",
            "counterexample_ref": f"l2:{selected['row_content_hash']}",
            "attempt_input_content_hash": attempt_input_content_hash,
            "cycle_index": 0,
            "consumer_owner": PRODUCER,
            "reentry": "same_generation_cycle_index",
        },
        data_requirement_specs=(spec,),
        world_snapshot=world,
        owner_gateway=RealAcquisitionOwnerGateway(repo_root=root, captured_at=capture_time),
        useful_design_rate_before=0.0,
        generated_at=capture_time,
    )
    receipt_payload = receipt.model_dump(mode="json")
    receipt_content = _n7_owner_evidence_projection(receipt_payload)
    owner_artifacts = _list_of_mappings(receipt_payload.get("owner_artifacts"))
    raw_response_checks = [
        {
            "artifact_ref": artifact.get("artifact_ref"),
            "raw_response_hash": _mapping(artifact.get("payload")).get("raw_owner_response_hash"),
            "recomputed_raw_response_hash": _n7_owner_response_hash(
                _mapping(_mapping(artifact.get("payload")).get("owner_response"))
            ),
        }
        for artifact in owner_artifacts
    ]
    for check in raw_response_checks:
        check["matches"] = check["raw_response_hash"] == check["recomputed_raw_response_hash"]
    rejection_reason = _n7_pack_entry_rejection_reason(owner_artifacts)
    receipt_issues = list(validate_acquisition_receipt(receipt))
    receipt_is_rederivable = (
        not receipt_issues
        and receipt.compiled_spec_count == 1
        and len(owner_artifacts) == 1
        and len(receipt.journal_entries) == 1
        and all(bool(row["matches"]) for row in raw_response_checks)
    )
    return {
        "receipt_count": 1,
        "attempt_input_content_hash": attempt_input_content_hash,
        "attempt_effective_owner_config": _n7_effective_owner_config(),
        "attempt_status": receipt.status,
        "attempted_variable": instrument,
        "attempt_source_l2_row_content_hash": selected["row_content_hash"],
        "one_live_variable_per_attempt": True,
        "receipt_content": receipt_content,
        "receipt_content_hash": _n7_owner_evidence_hash(receipt_payload),
        "owner_rederive_status": "pass" if receipt_is_rederivable else "fail",
        "receipt_validation_issues": receipt_issues,
        "raw_response_hash_checks": raw_response_checks,
        "pack_entry_eligible": False,
        "pack_entry_rejection_reason": rejection_reason,
        "journal_persistence_status": "receipt_embedded_in_content_addressed_pack_manifest",
        "runtime_metrics": _n7_operational_metadata(receipt_payload),
    }


def _build_smoke_problem(census: Mapping[str, Any], facts: Mapping[str, Any]) -> dict[str, Any]:
    lever_rows = _list_of_mappings(facts.get("l2_levers"))
    selected = _preferred_lever(lever_rows)
    nonpanel_outcome = next(
        row
        for row in _list_of_mappings(facts.get("outcome_rows"))
        if not bool(row.get("panel_shape"))
    )
    candidate_levers = [
        CandidateLever(
            lever_id=_identifier(str(row["cause"])),
            operator_kind=_identifier(str(row["cause"])),
            instrument=str(row["cause"]),
            target_slot=_identifier(str(row["effect"])),
        )
        for row in lever_rows
    ]
    problem = DesignProblem(
        design_problem_id="education_second_domain_smoke",
        problem_statement=(
            "Improve education outcomes through owner-derived intervention concepts without "
            "claiming unsupported world-slot writability or promotion authority."
        ),
        domain=str(facts["chosen_candidate"]),
        nl_provenance=NLProvenance(
            raw_request="Improve education outcomes through evidence-backed interventions.",
            source_surface="gy_n10a_second_domain_pack",
            source_context={"census_content_hash": census["census_content_hash"]},
        ),
        authority_profile=AuthorityProfile(
            requester_authority="research_lab",
            requested_authority_level="research",
            mandate="GY-N10a cycle-entry smoke only; no promotion authority.",
            authority_refs=["architecture/policy_design_case/layer3_gy_second_domain_pack.json"],
        ),
        jurisdiction_time=JurisdictionTimeSemantics(
            region="cross_country",
            valid_time="2022",
            as_of="2026-07-09",
            policy_time="2022",
            data_time="2022",
        ),
        objectives=[
            DesignObjective(
                objective_id="improve_education_outcomes",
                description="Improve measured education outcomes.",
                metric_id=str(nonpanel_outcome["canonical_var"]),
            )
        ],
        constraints=[
            DesignConstraint(
                constraint_id="no_unverified_promotion",
                description="No candidate may promote without verified grounding and value evidence.",
                hard=True,
                admissibility_basis="request_text",
                source_text="Do not promote unverified candidates.",
            )
        ],
        stakeholders=[
            DesignStakeholder(
                stakeholder_id="learners",
                name="Learners",
                role="affected_population",
            )
        ],
        outcome_of_interest=OutcomeOfInterest(
            target_variable=str(nonpanel_outcome["canonical_var"]),
            metric_id=str(nonpanel_outcome["canonical_var"]),
            estimand="average_treatment_effect",
        ),
        candidate_lever_space=CandidateLeverSpace(
            allowed_operator_kinds=[item.operator_kind for item in candidate_levers],
            candidate_levers=candidate_levers,
        ),
        evidence_acquisition_needs=EvidenceAcquisitionNeeds(
            needs=[
                EvidenceNeed(
                    need_id="education_grounding",
                    question="Which owner-derived evidence binds this education intervention?",
                    required_for="A-side grounding",
                    status="required",
                    source_hint="L2 scholar knowledge graph",
                    artifact_ref=f"sha256:{str(selected['row_content_hash']).removeprefix('sha256:')}",
                )
            ]
        ),
        runtime_hints={"generation_cycle_grammar": ("seed",)},
    )
    payload = {
        "schema_version": SCHEMA_VERSION,
        "artifact_kind": "policy_design_case.gy_n10a.smoke_design_problem",
        "rule_version": RULE_VERSION,
        "producer": PRODUCER,
        "lever_owner_evidence": {
            "l2_query_id": _mapping(_mapping(census["candidates"])[facts["chosen_candidate"]])
            .get("l2_scholar_kg", {})
            .get("query_id"),
            "lever_row_content_hash": selected["row_content_hash"],
            "target_slot_status": "candidate_unbound_world_slot",
        },
        "design_problem": problem.model_dump(mode="json"),
    }
    return _with_content_hash(payload, "smoke_problem_content_hash")


def _build_cycle_trace(
    root: Path,
    smoke_problem: Mapping[str, Any],
    *,
    expected_source_freeze: str | None = None,
    cycle_substrate_context: CycleSubstrateContext | None = None,
    n4_owner_capture: Mapping[str, Any] | None = None,
    allow_live_n4_capture: bool = False,
    allow_historical_n4_replay: bool = True,
    n4_capture_journal: Path | None = None,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> dict[str, Any]:
    """Run the real N4->N6 route from one content-bound capture or live attempt."""

    if not allow_historical_n4_replay and not (cycle_substrate_context and n4_owner_capture):
        raise ValueError("education_n4_current_capture_required")
    problem = DesignProblem.model_validate(smoke_problem["design_problem"])
    workspace_root = source_context.workspace_root if source_context is not None else root
    if source_context is not None:
        source_context.require_source_owner_root(root)
        if n4_capture_journal is not None and not n4_capture_journal.is_absolute():
            n4_capture_journal = workspace_root / n4_capture_journal
    if cycle_substrate_context is None:
        frozen = _load_frozen_bundle(root)
        cycle_substrate_context = _build_frozen_cycle_substrate_context(
            root,
            bundle=frozen,
            design_problem=problem,
        )
        if n4_owner_capture is None:
            n4_owner_capture = _mapping(_mapping(frozen.get("cycle_trace")).get("n4_owner_capture"))
    if n4_owner_capture is None and not allow_live_n4_capture and n4_capture_journal is None:
        frozen_trace = _read_json(root / CYCLE_TRACE_OUTPUT)
        n4_owner_capture = _mapping(frozen_trace.get("n4_owner_capture"))
    if cycle_substrate_context.design_problem_ref != gy_content_hash(
        problem.model_dump(mode="json")
    ):
        raise ValueError("education_cycle_context_problem_mismatch")
    if allow_live_n4_capture and n4_capture_journal is not None:
        raise ValueError("education_n4_capture_actions_conflict")
    if not allow_historical_n4_replay and (allow_live_n4_capture or n4_capture_journal):
        raise ValueError("education_n4_current_capture_required")
    if not allow_live_n4_capture and n4_capture_journal is None and not n4_owner_capture:
        raise ValueError("education_n4_owner_capture_missing")

    capture_hash = str(_mapping(n4_owner_capture).get("recording_content_hash") or "live")
    source_profile_key = "single-root"
    if source_context is not None:
        source_profile_key = "|".join(
            (
                source_context.source_owner_root.as_posix(),
                source_context.workspace_root.as_posix(),
                source_context.manifest_sha256,
            )
        )
    cache_key = (
        root.resolve().as_posix(),
        str(smoke_problem.get("smoke_problem_content_hash") or ""),
        str(cycle_substrate_context.content_hash),
        capture_hash,
        source_profile_key,
    )
    cacheable = allow_historical_n4_replay and not (allow_live_n4_capture or n4_capture_journal)
    if cacheable and cache_key in _CYCLE_TRACE_CACHE:
        return copy.deepcopy(_CYCLE_TRACE_CACHE[cache_key])

    async def run() -> tuple[
        GenerationCycleRun,
        DesignGenerationOrganRun,
        dict[str, Any],
        dict[str, Any],
        tuple[GyComparisonAdmission, ...],
    ]:
        capture_metrics: dict[str, Any] = {}
        captured_organ_run: DesignGenerationOrganRun | None = None
        active_capture = copy.deepcopy(_mapping(n4_owner_capture))
        if n4_capture_journal is not None:
            (
                active_capture,
                capture_metrics,
                captured_organ_run,
            ) = await _capture_n4_owner_from_journal(
                root,
                problem=problem,
                cycle_substrate_context=cycle_substrate_context,
                journal_path=n4_capture_journal,
                workspace_root=workspace_root,
                source_context=source_context,
            )
        elif allow_live_n4_capture:
            (
                active_capture,
                capture_metrics,
                captured_organ_run,
            ) = await _capture_live_n4_owner(
                root,
                problem=problem,
                cycle_substrate_context=cycle_substrate_context,
                workspace_root=workspace_root,
                source_context=source_context,
            )
        else:
            issues = _n4_owner_capture_issues(
                active_capture,
                problem=problem,
                cycle_substrate_context=cycle_substrate_context,
            )
            if issues and not allow_historical_n4_replay:
                raise ValueError("education_n4_current_capture_invalid:" + ",".join(issues))
            if issues:
                (
                    active_capture,
                    capture_metrics,
                    captured_organ_run,
                ) = await _replay_historical_n4_owner_capture(
                    root,
                    capture=active_capture,
                    problem=problem,
                    cycle_substrate_context=cycle_substrate_context,
                )
        _require_valid_n4_owner_capture(
            active_capture,
            problem=problem,
            cycle_substrate_context=cycle_substrate_context,
        )
        generation_port = _RecordedN4OwnerPort(
            repo_root=root,
            cycle_substrate_context=cycle_substrate_context,
            capture=active_capture,
            cached_organ_run=captured_organ_run,
        )
        from polisyos.core.artifacts import FileSystemCAS
        from polisyos.runtime.quality.confidence_ledger import (
            ConfidenceLedgerSession,
        )
        from polisyos.runtime.quality.promotion_sequence import (
            CanonicalN9PromotionPort,
            CanonicalPromotionReceipt,
            N9DesignProblemBinding,
            admit_canonical_promotion_receipt_for_comparison,
            confidence_risk_scope_for_problem,
        )

        binding = N9DesignProblemBinding.from_problem(problem)
        with TemporaryDirectory(
            prefix="gy-n10a-n9-verification-",
            dir=workspace_root if source_context is not None else None,
        ) as temp_dir:
            state_root = Path(temp_dir)
            if source_context is not None:
                state_root = source_context.require_workspace_tree(state_root)
                source_context.require_workspace_path(state_root / "cas")
                source_context.require_workspace_path(state_root / "state")
            session = ConfidenceLedgerSession._for_verification(
                root,
                risk_scope=confidence_risk_scope_for_problem(binding),
                artifact_store=FileSystemCAS(state_root / "cas"),
                state_root=state_root / "state",
            )
            controller = GenerationCycleController(
                generation_port=generation_port,
                promotion_port=CanonicalN9PromotionPort._for_verification(
                    repo_root=root,
                    confidence_ledger_session=session,
                ),
                repo_root=root,
                cycle_substrate_context=cycle_substrate_context,
                authority_scope="contract_testing",
            )
            run_result = await controller.run(
                problem,
                budget_state=BudgetState(
                    limits={"run": BudgetLimit(key="run", max_usd=Decimal("5.0"))}
                ),
                min_cycles=2,
                max_cycles=1,
            )
            summaries = {
                summary.candidate_id: summary for summary in run_result.candidate_summaries
            }
            admissions: list[GyComparisonAdmission] = []
            for receipt_payload in run_result.promotion_port.receipts:
                receipt = CanonicalPromotionReceipt.model_validate(receipt_payload)
                summary = summaries.get(receipt.candidate_id)
                if summary is None:
                    raise ValueError("n10a_promotion_candidate_owner_binding_invalid")
                admissions.append(
                    admit_canonical_promotion_receipt_for_comparison(
                        receipt,
                        repo_root=root,
                        confidence_ledger_session=session,
                        candidate_summary=summary,
                        design_problem=problem,
                        value_receipt=summary.value_receipt,
                    )
                )
        if generation_port.last_organ_run is None:
            raise ValueError("education_n4_owner_replay_not_attempted")
        replay_projection = _n4_owner_result_projection(generation_port.last_organ_run)
        if replay_projection != _mapping(active_capture.get("owner_result_projection")):
            replay_receipt = _mapping(active_capture.get("historical_replay_receipt"))
            active_capture = _assemble_n4_owner_capture(
                generation_port.last_organ_run,
                problem=problem,
                cycle_substrate_context=cycle_substrate_context,
                journal_receipt=_mapping(active_capture.get("journal_receipt")),
                recording_source=str(active_capture.get("recording_source") or ""),
                capture_environment={
                    str(key): str(value)
                    for key, value in _mapping(
                        active_capture.get("effective_runtime_environment")
                    ).items()
                },
                historical_replay_receipt=replay_receipt or None,
            )
        if replay_projection != _mapping(active_capture.get("owner_result_projection")):
            raise ValueError("education_n4_owner_capture_replay_drift")
        return (
            run_result,
            generation_port.last_organ_run,
            active_capture,
            capture_metrics,
            tuple(admissions),
        )

    run_result, organ_run, active_capture, capture_metrics, admissions = asyncio.run(run())
    stage_attempts = _cycle_stage_attempts(
        run_result=run_result,
        organ_run=organ_run,
        cycle_substrate_context=cycle_substrate_context,
        n4_owner_capture=active_capture,
    )
    transport_context = cycle_substrate_context.transport_context
    expected_transport_covariates = (
        tuple(sorted(covariate.canonical_var for covariate in transport_context.covariates))
        if transport_context is not None
        else ()
    )
    n8_transport_evidence = _n8_transport_gap_closure_from_root(
        root,
        expected_education_covariates=expected_transport_covariates,
        expected_source_freeze=expected_source_freeze,
    )
    raw_run_payload = run_result.model_dump(mode="json")
    run_payload, runtime_metrics = _normalize_n6_run_payload(raw_run_payload)
    run_plan = build_gy_comparison_projection_plan(run_payload, admissions=admissions)
    runtime_metrics.update(capture_metrics)
    normalized_run = GenerationCycleRun.model_validate(run_payload)
    validation_issues = list(validate_generation_cycle_run(normalized_run))
    n6_validation_evidence = _n6_single_terminal_gap_closure(
        normalized_run,
        comparison_plan=run_plan,
    )
    trace_identity = {
        "substrate_input_content_hash": (cycle_substrate_context.substrate_input_content_hash),
        "world_model_record_content_hash": (
            cycle_substrate_context.world_model_record_content_hash
        ),
    }
    baseline_diff = recompute_baseline_diff(
        {
            **trace_identity,
            "stage_attempts": stage_attempts,
            "generation_cycle_run": run_payload,
        },
        load_committed_baseline(root),
    )
    payload = {
        "schema_version": SCHEMA_VERSION,
        "artifact_kind": "policy_design_case.gy_n10a.cycle_entry_trace",
        "rule_version": RULE_VERSION,
        "producer": PRODUCER,
        "smoke_problem_content_hash": smoke_problem["smoke_problem_content_hash"],
        "substrate_input_content_hash": (cycle_substrate_context.substrate_input_content_hash),
        "source_pack_content_hash": cycle_substrate_context.source_pack_content_hash,
        "cycle_substrate_context_content_hash": cycle_substrate_context.content_hash,
        "world_model_record_content_hash": (
            cycle_substrate_context.world_model_record_content_hash
        ),
        "n4_owner_capture": active_capture,
        "generation_owner_status": "real_n4_owner_content_addressed_replay",
        "execution_status": "completed",
        "smoke_status": "typed_terminal_after_real_n4_and_grounding_attempt",
        "stage_attempts": stage_attempts,
        "baseline_diff": baseline_diff,
        "gap_triage": _stage_1_gap_triage(
            stage_attempts,
            cycle_trace=trace_identity,
            n8_transport_evidence=n8_transport_evidence,
            n6_validation_evidence=n6_validation_evidence,
        ),
        "content_hash_excluded_fields": ["runtime_metrics"],
        "runtime_metrics": runtime_metrics,
        "generation_cycle_run": run_payload,
        "n6_validation_issues": validation_issues,
        "known_runtime_gap": {
            "code": "n6_single_terminal_validation_gap",
            "present": any(
                str(issue.get("code")) == "positive_cycle_denominator_missing"
                for issue in validation_issues
            ),
        },
    }
    plan = build_gy_comparison_projection_plan(payload, admissions=admissions)
    _set_cycle_trace_comparison_identity(payload, plan)
    trace = _with_content_hash(
        payload,
        "trace_content_hash",
        excluded_fields=("runtime_metrics",),
    )
    if cacheable:
        _CYCLE_TRACE_CACHE[cache_key] = copy.deepcopy(trace)
    return trace


def _build_live_cycle_substrate_context(
    root: Path,
    *,
    census: Mapping[str, Any],
    substrate_input: Mapping[str, Any],
    design_problem: DesignProblem,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> CycleSubstrateContext:
    """Build one context directly from freshly derived pack-shaped evidence."""

    source_root = (
        source_context.require_source_owner_root(root) if source_context is not None else root
    )
    projection = {
        "selected_domain": substrate_input["selected_domain"],
        "components": copy.deepcopy(substrate_input["components"]),
        "owner_query_results": copy.deepcopy(substrate_input["owner_query_results"]),
        "content_addressing": {
            "historical_source_pack_content_hash": (_historical_n10a_pack_content_hash(root)),
            "substrate_input_content_hash": substrate_input["substrate_input_content_hash"],
        },
        "content_hash_excluded_fields": ["runtime_metrics"],
    }
    projection = _with_content_hash(
        projection,
        "manifest_content_hash",
        excluded_fields=("runtime_metrics",),
    )
    return _build_cycle_substrate_context_from_bundle(
        root,
        bundle={"census": census, "pack": projection},
        design_problem=design_problem,
        intervention_substrate=load_l6_intervention_substrate(
            root,
            source_owner_root=source_root if source_context is not None else None,
        ),
        source_context=source_context,
    )


def _build_frozen_cycle_substrate_context(
    root: Path,
    *,
    bundle: Mapping[str, Any],
    design_problem: DesignProblem,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> CycleSubstrateContext:
    """Build one context after verifying the committed pack evidence."""

    source_root = source_context.require_source_owner_root(root) if source_context else root
    return _build_cycle_substrate_context_from_bundle(
        root,
        bundle=bundle,
        design_problem=design_problem,
        intervention_substrate=load_l6_intervention_substrate(
            root,
            source_owner_root=source_root if source_context is not None else None,
        ),
        source_context=source_context,
    )


def _build_historical_replay_cycle_substrate_context(
    root: Path,
    *,
    bundle: Mapping[str, Any],
    design_problem: DesignProblem,
) -> CycleSubstrateContext:
    """Reconstruct frozen candidate evidence without admitting it as current L6."""

    return _build_cycle_substrate_context_from_bundle(
        root,
        bundle=bundle,
        design_problem=design_problem,
        intervention_substrate=None,
        rederive_current_owner=False,
    )


def _build_cycle_substrate_context_from_bundle(
    root: Path,
    *,
    bundle: Mapping[str, Any],
    design_problem: DesignProblem,
    intervention_substrate: InterventionSubstrateBundle | None,
    rederive_current_owner: bool = True,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> CycleSubstrateContext:
    """Reuse canonical registry/WMR/L6 owners for one verified pack projection."""

    code_root = Path(root).resolve()
    if source_context is not None:
        source_context.require_source_owner_root(code_root)
    pack = _mapping(bundle.get("pack"))
    components = _mapping(pack.get("components"))
    registry = SubstrateRegistry.model_validate(
        _mapping(_mapping(pack.get("owner_query_results")).get("s0_registry")).get(
            "registry_payload"
        )
    )
    selected_hashes = tuple(
        _list_of_strings(
            _mapping(components.get("substrate_registry")).get("selected_entry_hashes")
        )
    )
    outcome = design_problem.outcome_of_interest.target_variable
    policy_slot_ids = tuple(
        dict.fromkeys(
            (
                outcome,
                *(
                    str(row.get("target_concept") or "")
                    for row in _list_of_mappings(
                        _mapping(components.get("lever_vocabulary")).get("entries")
                    )
                    if str(row.get("target_concept") or "")
                ),
            )
        )
    )
    world_model_record = _build_boundary_world_model_record(
        repo_root=code_root,
        problem=design_problem,
        outcome=outcome,
        policy_slot_ids=policy_slot_ids,
        substrate_registry=registry,
        selected_registry_entry_hashes=selected_hashes,
    )
    return _project_second_domain_cycle_substrate_context(
        bundle,
        repo_root=code_root,
        design_problem=design_problem,
        world_model_record=world_model_record,
        intervention_substrate=intervention_substrate,
        rederive_current_owner=rederive_current_owner,
        source_context=source_context,
    )


async def _capture_live_n4_owner(
    root: Path,
    *,
    problem: DesignProblem,
    cycle_substrate_context: CycleSubstrateContext,
    workspace_root: Path | None = None,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> tuple[dict[str, Any], dict[str, Any], DesignGenerationOrganRun]:
    """Make one journal-first provider attempt through the canonical N4 owner."""

    journal_root = workspace_root.resolve() if workspace_root is not None else root
    journal_path = (
        journal_root
        / ".tmp"
        / "gy-n10-stage1-n4"
        / (problem.design_problem_id + "-" + str(time.time_ns()) + ".jsonl")
    )
    if source_context is not None:
        journal_path = source_context.require_workspace_path(journal_path)
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    if source_context is not None:
        journal_path = source_context.require_workspace_path(journal_path)
        source_context.require_workspace_tree(journal_path.parent)
    live_environment = {
        **_N4_LIVE_CAPTURE_ENV,
        "POLISYOS_N4_CALL_JOURNAL_PATH": str(journal_path),
    }
    with _temporary_environment(live_environment):
        organ_run = await generate_design_candidate_bundle_under_a(
            problem,
            model_id=N4_CAPTURE_MODEL_ID,
            repo_root=root,
            min_diverse_candidates=3,
            cycle_substrate_context=cycle_substrate_context,
        )
    return _n4_owner_capture_from_organ_run(
        organ_run,
        problem=problem,
        cycle_substrate_context=cycle_substrate_context,
        journal_path=journal_path,
        source_context=source_context,
        recording_source="live_gateway_real_n4_owner_journal_first",
        capture_environment=live_environment,
    )


async def _capture_n4_owner_from_journal(
    root: Path,
    *,
    problem: DesignProblem,
    cycle_substrate_context: CycleSubstrateContext,
    journal_path: Path,
    workspace_root: Path | None = None,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> tuple[dict[str, Any], dict[str, Any], DesignGenerationOrganRun]:
    """Accept one paid live journal only after replay through current owners."""

    journal_root = workspace_root.resolve() if workspace_root is not None else root
    resolved_journal = journal_path
    if not resolved_journal.is_absolute():
        resolved_journal = journal_root / resolved_journal
    try:
        if source_context is not None:
            resolved_journal = source_context.require_workspace_path(resolved_journal)
            local_tmp = source_context.require_workspace_path(journal_root / ".tmp")
        else:
            resolved_journal = resolved_journal.resolve()
            local_tmp = (journal_root / ".tmp").resolve()
        resolved_journal.relative_to(local_tmp)
    except ValueError as exc:
        raise ValueError("education_n4_capture_journal_outside_local_tmp") from exc
    responses = _n4_capture_responses_from_journal(resolved_journal)
    recording = {
        "model_id": N4_CAPTURE_MODEL_ID,
        "responses": responses,
    }
    with _temporary_environment(_N4_LIVE_CAPTURE_ENV):
        organ_run = await generate_design_candidate_bundle_under_a(
            problem,
            model_id=N4_CAPTURE_MODEL_ID,
            llm_client=RecordedGenerationReplayClient(recording),
            repo_root=root,
            min_diverse_candidates=3,
            cycle_substrate_context=cycle_substrate_context,
        )
    return _n4_owner_capture_from_organ_run(
        organ_run,
        problem=problem,
        cycle_substrate_context=cycle_substrate_context,
        journal_path=resolved_journal,
        source_context=source_context,
        recording_source="live_gateway_journal_replayed_through_current_n4_owner",
        capture_environment=_N4_LIVE_CAPTURE_ENV,
    )


def _assemble_n4_owner_capture(
    organ_run: DesignGenerationOrganRun,
    *,
    problem: DesignProblem,
    cycle_substrate_context: CycleSubstrateContext,
    journal_receipt: Mapping[str, Any],
    recording_source: str,
    capture_environment: Mapping[str, str],
    historical_replay_receipt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one path-independent capture from verified owner and journal evidence."""

    _require_n4_capture_attempt(organ_run)
    projection = _n4_owner_result_projection(organ_run)
    projection_issues = _n4_owner_projection_issues(
        projection,
        cycle_substrate_context=cycle_substrate_context,
    )
    if projection_issues:
        raise ValueError("education_n4_live_capture_rejected:" + ",".join(projection_issues))
    responses = _n4_capture_responses(organ_run)
    expected_journal_rows = _n4_call_evidence_rows(organ_run)
    if (
        historical_replay_receipt is None
        and journal_receipt.get("call_evidence_rows") != expected_journal_rows
    ):
        raise ValueError(
            "education_n4_live_capture_journal_denominator_mismatch:"
            + _canonical_json(
                {
                    "journal_rows": journal_receipt.get("call_evidence_rows"),
                    "owner_rows": expected_journal_rows,
                }
            )
        )
    effective_config = _mapping(projection.get("effective_runtime_config"))
    config = EffectiveGenerationRuntimeConfig.model_validate(effective_config)
    runtime_environment = _recorded_runtime_environment_values(config)
    runtime_environment.update(
        {
            "POLISYOS_CRITIC_LLM_RETRIES": capture_environment["POLISYOS_CRITIC_LLM_RETRIES"],
            "POLISYOS_FORMALIZER_SCHEMA_HEALING_MODE": capture_environment[
                "POLISYOS_FORMALIZER_SCHEMA_HEALING_MODE"
            ],
        }
    )
    capture = {
        "schema_version": "policyos.policy_design_case.gy_n10.n4_owner_capture.v1",
        "artifact_kind": "policy_design_case.gy_n10.n4_owner_capture",
        "producer": PRODUCER,
        "recording_source": recording_source,
        "model_id": N4_CAPTURE_MODEL_ID,
        "input_binding": _n4_owner_capture_input_binding(
            problem,
            cycle_substrate_context,
        ),
        "response": responses[0],
        "responses": responses,
        "effective_runtime_environment": runtime_environment,
        "owner_result_projection": projection,
        "journal_receipt": journal_receipt,
    }
    if historical_replay_receipt is not None:
        capture["historical_replay_receipt"] = copy.deepcopy(dict(historical_replay_receipt))
    capture["recording_content_hash"] = _hash(
        {key: value for key, value in capture.items() if key != "recording_content_hash"}
    )
    _require_valid_n4_owner_capture(
        capture,
        problem=problem,
        cycle_substrate_context=cycle_substrate_context,
    )
    return capture


def _require_n4_capture_attempt(organ_run: DesignGenerationOrganRun) -> None:
    """Keep the upstream stop ahead of journal or replay count diagnostics."""
    result = organ_run.result
    if result.llm_calls or result.status == "generated":
        return
    reason: str = result.status
    for artifact in result.degraded_artifacts:
        if (
            artifact.organ == "grounding_relation"
            and artifact.reason == "cg1_index_prewarm_reference_unavailable"
        ):
            reason = artifact.reason
            if artifact.details.get("limitation_code") == "historical_l2_confidence_withheld":
                reason += ":historical_l2_confidence_withheld"
            break
    raise ValueError(f"education_n4_blocked_before_calls:{reason}")


def _n4_owner_capture_from_organ_run(
    organ_run: DesignGenerationOrganRun,
    *,
    problem: DesignProblem,
    cycle_substrate_context: CycleSubstrateContext,
    journal_path: Path,
    recording_source: str,
    capture_environment: Mapping[str, str],
    source_context: CandidateSubstrateSourceContext | None = None,
) -> tuple[dict[str, Any], dict[str, Any], DesignGenerationOrganRun]:
    """Build one path-independent capture after the native result passes."""

    if source_context is not None:
        journal_path = source_context.require_workspace_path(journal_path)
    _require_n4_capture_attempt(organ_run)
    journal_receipt = _n4_call_journal_receipt(journal_path)
    capture = _assemble_n4_owner_capture(
        organ_run,
        problem=problem,
        cycle_substrate_context=cycle_substrate_context,
        journal_receipt=journal_receipt,
        recording_source=recording_source,
        capture_environment=capture_environment,
    )
    return (
        capture,
        {
            "n4_source_capture_call_wall_seconds": (_n4_journal_call_wall_seconds(journal_path)),
            "n4_live_capture_journal_entry_count": journal_receipt["journal_entry_count"],
        },
        organ_run,
    )


_HISTORICAL_N4_RECORDING_SOURCE = (
    "historical_capture_raw_responses_replayed_through_current_n4_owner"
)
_HISTORICAL_N4_REPLAY_ISSUES = frozenset(
    {
        "n4_owner_capture_input_binding_mismatch",
        "n4_owner_historical_replay_problem_ref_mismatch",
        "n4_owner_lever_context_binding_mismatch",
        "n4_owner_lever_substrate_binding_mismatch",
        "n4_owner_lever_wmr_binding_mismatch",
    }
)
_LEGACY_HISTORICAL_N4_REPLAY_ISSUES = _HISTORICAL_N4_REPLAY_ISSUES - {
    "n4_owner_lever_substrate_binding_mismatch"
}
_HISTORICAL_N4_ROLLBACK_REPLAY_ISSUES = _HISTORICAL_N4_REPLAY_ISSUES | {
    "n4_owner_historical_problem_ref_invalid"
}
_LEGACY_HISTORICAL_N4_ROLLBACK_REPLAY_ISSUES = _LEGACY_HISTORICAL_N4_REPLAY_ISSUES | {
    "n4_owner_historical_problem_ref_invalid"
}
_HISTORICAL_N4_REPLAY_BINDING_FIELDS = frozenset(
    {
        "design_problem_ref",
        "substrate_input_content_hash",
        "cycle_substrate_context_content_hash",
        "substrate_registry_content_hash",
        "world_model_record_id",
        "world_model_record_content_hash",
    }
)
_LEGACY_HISTORICAL_N4_REPLAY_BINDING_FIELDS = frozenset(
    {
        "design_problem_ref",
        "cycle_substrate_context_content_hash",
    }
)


def _problem_without_census_provenance(problem: DesignProblem) -> dict[str, Any]:
    """Remove only the N10a census checksum from a problem comparison."""

    payload = problem.model_dump(mode="json")
    provenance = copy.deepcopy(_mapping(payload.get("nl_provenance")))
    source_context = copy.deepcopy(_mapping(provenance.get("source_context")))
    census_hash = source_context.pop("census_content_hash", None)
    if not isinstance(census_hash, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", census_hash):
        raise ValueError("education_n4_historical_problem_census_ref_missing")
    provenance["source_context"] = source_context
    payload["nl_provenance"] = provenance
    return payload


def _historical_n4_replay_issues_are_eligible(
    *,
    capture: Mapping[str, Any],
    historical_problem: DesignProblem,
    current_problem: DesignProblem,
    issues: frozenset[str],
) -> bool:
    """Recognize direct drift or a verified return to the prior problem identity."""

    if issues in {
        _HISTORICAL_N4_REPLAY_ISSUES,
        _LEGACY_HISTORICAL_N4_REPLAY_ISSUES,
    }:
        return True
    if issues not in {
        _HISTORICAL_N4_ROLLBACK_REPLAY_ISSUES,
        _LEGACY_HISTORICAL_N4_ROLLBACK_REPLAY_ISSUES,
    }:
        return False
    receipt = _mapping(capture.get("historical_replay_receipt"))
    historical_problem_ref = gy_content_hash(historical_problem.model_dump(mode="json"))
    current_problem_ref = gy_content_hash(current_problem.model_dump(mode="json"))
    return bool(
        receipt.get("current_design_problem_ref") == historical_problem_ref
        and receipt.get("historical_design_problem_ref") == current_problem_ref
        and receipt.get("problem_semantic_projection")
        == _problem_without_census_provenance(current_problem)
    )


def _historical_n4_replay_receipt(
    *,
    capture: Mapping[str, Any],
    historical_problem: DesignProblem,
    current_problem: DesignProblem,
    current_call_rows: Sequence[Mapping[str, Any]],
    changed_binding_fields: frozenset[str],
) -> dict[str, Any]:
    """Bind historical live prompts to current semantically equivalent prompts."""

    journal_rows = _list_of_mappings(
        _mapping(capture.get("journal_receipt")).get("call_evidence_rows")
    )
    if len(journal_rows) != len(current_call_rows):
        raise ValueError("education_n4_historical_replay_call_denominator_mismatch")
    stable_call_fields = (
        "call_index",
        "role_hint",
        "status",
        "model_id",
        "raw_response_hash",
    )
    call_rebindings: list[dict[str, Any]] = []
    for historical_row, current_row in zip(
        journal_rows,
        current_call_rows,
        strict=True,
    ):
        if any(historical_row.get(field) != current_row.get(field) for field in stable_call_fields):
            raise ValueError("education_n4_historical_replay_call_identity_drift")
        call_rebindings.append(
            {
                "call_index": current_row.get("call_index"),
                "role_hint": current_row.get("role_hint"),
                "raw_response_hash": current_row.get("raw_response_hash"),
                "historical_prompt_hash": historical_row.get("prompt_hash"),
                "replay_prompt_hash": current_row.get("prompt_hash"),
            }
        )
    semantic_projection = _problem_without_census_provenance(current_problem)
    if semantic_projection != _problem_without_census_provenance(historical_problem):
        raise ValueError("education_n4_historical_problem_semantic_drift")
    payload = {
        "schema_version": "policyos.policy_design_case.gy_n10.n4_replay_receipt.v1",
        "historical_capture_content_hash": capture.get("recording_content_hash"),
        "historical_design_problem_ref": gy_content_hash(
            historical_problem.model_dump(mode="json")
        ),
        "current_design_problem_ref": gy_content_hash(current_problem.model_dump(mode="json")),
        "problem_semantic_projection": semantic_projection,
        "changed_binding_fields": sorted(changed_binding_fields),
        "call_rebindings": call_rebindings,
    }
    return _with_content_hash(payload, "receipt_content_hash")


async def _replay_historical_n4_owner_capture(
    root: Path,
    *,
    capture: Mapping[str, Any],
    problem: DesignProblem,
    cycle_substrate_context: CycleSubstrateContext,
) -> tuple[dict[str, Any], dict[str, Any], DesignGenerationOrganRun]:
    """Replay verified historical bytes only across census-provenance drift."""

    frozen = _load_frozen_bundle(root)
    historical_problem = DesignProblem.model_validate(
        _mapping(frozen.get("smoke_problem")).get("design_problem")
    )
    historical_issues = _historical_n4_owner_capture_issues(
        root,
        bundle=frozen,
        capture=capture,
        problem=historical_problem,
    )
    if historical_issues:
        raise ValueError(
            "education_n4_owner_capture_invalid:" + ",".join(sorted(set(historical_issues)))
        )
    if _problem_without_census_provenance(historical_problem) != _problem_without_census_provenance(
        problem
    ):
        raise ValueError("education_n4_historical_problem_semantic_drift")

    current_issues = frozenset(
        _n4_owner_capture_issues(
            capture,
            problem=problem,
            cycle_substrate_context=cycle_substrate_context,
        )
    )
    if not _historical_n4_replay_issues_are_eligible(
        capture=capture,
        historical_problem=historical_problem,
        current_problem=problem,
        issues=current_issues,
    ):
        raise ValueError(
            "education_n4_historical_capture_not_replay_eligible:"
            + ",".join(sorted(current_issues))
        )
    recorded_binding = _mapping(capture.get("input_binding"))
    current_binding = _n4_owner_capture_input_binding(
        problem,
        cycle_substrate_context,
    )
    changed_binding_fields = frozenset(
        key
        for key in set(recorded_binding) | set(current_binding)
        if recorded_binding.get(key) != current_binding.get(key)
    )
    if changed_binding_fields not in {
        _HISTORICAL_N4_REPLAY_BINDING_FIELDS,
        _LEGACY_HISTORICAL_N4_REPLAY_BINDING_FIELDS,
    }:
        raise ValueError(
            "education_n4_historical_capture_binding_drift:"
            + ",".join(sorted(changed_binding_fields))
        )

    responses = copy.deepcopy(_list_of_mappings(capture.get("responses")))
    recording = {
        "model_id": str(capture.get("model_id") or ""),
        "responses": responses,
    }
    with _n4_recorded_runtime_environment(capture):
        organ_run = await generate_design_candidate_bundle_under_a(
            problem,
            model_id=N4_CAPTURE_MODEL_ID,
            llm_client=RecordedGenerationReplayClient(recording),
            repo_root=root,
            min_diverse_candidates=3,
            cycle_substrate_context=cycle_substrate_context,
        )
    _require_n4_capture_attempt(organ_run)
    journal_receipt = copy.deepcopy(_mapping(capture.get("journal_receipt")))
    replay_receipt = _historical_n4_replay_receipt(
        capture=capture,
        historical_problem=historical_problem,
        current_problem=problem,
        current_call_rows=_n4_call_evidence_rows(organ_run),
        changed_binding_fields=changed_binding_fields,
    )
    refreshed = _assemble_n4_owner_capture(
        organ_run,
        problem=problem,
        cycle_substrate_context=cycle_substrate_context,
        journal_receipt=journal_receipt,
        recording_source=_HISTORICAL_N4_RECORDING_SOURCE,
        capture_environment=_mapping(capture.get("effective_runtime_environment")),
        historical_replay_receipt=replay_receipt,
    )
    return (
        refreshed,
        {
            "n4_source_capture_call_wall_seconds": 0.0,
            "n4_live_capture_journal_entry_count": journal_receipt["journal_entry_count"],
        },
        organ_run,
    )


def _n4_owner_result_projection(
    organ_run: DesignGenerationOrganRun,
) -> dict[str, Any]:
    """Project stable native N4 outputs without converting them into authority."""

    result = organ_run.result
    interventions = (
        tuple(organ_run.trinity_bundle.policy_spec.interventions)
        if organ_run.trinity_bundle is not None
        else ()
    )
    config_payload = (
        result.effective_runtime_config.model_dump(mode="json")
        if result.effective_runtime_config is not None
        else {}
    )
    if config_payload.get("cg1_index_prewarm_wall_seconds") is not None:
        config_payload["cg1_index_prewarm_wall_seconds"] = 0.0
    return {
        "status": result.status,
        "design_problem_ref": result.design_problem_ref,
        "model_id": result.model_id,
        "preflight_status": result.preflight.status,
        "draft_present": organ_run.draft is not None,
        "trinity_bundle_present": organ_run.trinity_bundle is not None,
        "critique_present": organ_run.critique is not None,
        "degraded_artifact_count": len(result.degraded_artifacts),
        "lever_space_prompt_slice_content_hash": (result.lever_space_prompt_slice.content_hash),
        "prompt_slice_operator_kinds": [
            entry.operator_kind for entry in result.lever_space_prompt_slice.entries
        ],
        "exact_call_prompt_hashes": [call.prompt_hash for call in result.llm_calls],
        "exact_formalizer_input_hashes": [
            call.prompt_hash for call in result.llm_calls if call.role_hint == "formalizer"
        ],
        "raw_response_hashes": [_hash(call.raw_llm_response) for call in result.llm_calls],
        "proposed_interventions": [
            {
                "proposal_id": f"gy_n4.{intervention.intervention_id}",
                "intervention_id": intervention.intervention_id,
                "operator_kind": str(
                    intervention.params.get("candidate_lever_id") or intervention.kind
                ),
                "trinity_kind": str(intervention.kind),
                "raw_candidate_hash": _hash(intervention.model_dump(mode="json")),
            }
            for intervention in interventions
        ],
        "grounding_dispositions": [
            disposition.model_dump(mode="json") for disposition in result.grounding_dispositions
        ],
        "grounding_disposition_summary": (
            result.grounding_disposition_summary.model_dump(mode="json")
        ),
        "effective_runtime_config": config_payload,
    }


def _n4_owner_projection_issues(
    projection: Mapping[str, Any],
    *,
    cycle_substrate_context: CycleSubstrateContext,
) -> list[str]:
    """Reject a real attempt that did not exercise every required owner bridge."""

    issues: list[str] = []
    expected_levers = {candidate.lever_id for candidate in cycle_substrate_context.candidate_levers}
    prompt_levers = set(_list_of_strings(projection.get("prompt_slice_operator_kinds")))
    proposals = _list_of_mappings(projection.get("proposed_interventions"))
    proposed_levers = {str(row.get("operator_kind") or "") for row in proposals}
    dispositions = _list_of_mappings(projection.get("grounding_dispositions"))
    expected_entry_hashes = {
        candidate.entry_content_hash for candidate in cycle_substrate_context.candidate_levers
    }
    if projection.get("status") != "generated":
        issues.append("n4_owner_status_not_generated")
    if not all(
        bool(projection.get(field))
        for field in ("draft_present", "trinity_bundle_present", "critique_present")
    ):
        issues.append("n4_owner_real_organ_artifact_missing")
    if int(projection.get("degraded_artifact_count") or 0) != 0:
        issues.append("n4_owner_degraded_artifact_present")
    if prompt_levers != expected_levers:
        issues.append("n4_owner_prompt_lever_denominator_mismatch")
    if not proposed_levers or not proposed_levers.issubset(expected_levers):
        issues.append("n4_owner_proposal_not_pack_bound")
    if not _list_of_strings(projection.get("exact_formalizer_input_hashes")):
        issues.append("n4_owner_formalizer_input_missing")
    if len(dispositions) != len(proposals):
        issues.append("n4_owner_grounding_denominator_mismatch")
    for disposition in dispositions:
        resolution_payload = _mapping(disposition.get("lever_resolution"))
        try:
            resolution = InterventionLeverRefusal.model_validate(resolution_payload)
        except ValueError:
            issues.append("n4_owner_lever_refusal_missing")
            continue
        if resolution.candidate_entry_content_hash not in expected_entry_hashes:
            issues.append("n4_owner_lever_entry_unbound")
        if resolution.substrate_input_content_hash != (
            cycle_substrate_context.substrate_input_content_hash
        ):
            issues.append("n4_owner_lever_substrate_binding_mismatch")
        if resolution.context_binding_hash != cycle_substrate_context.context_binding_hash:
            issues.append("n4_owner_lever_context_binding_mismatch")
        if resolution.world_model_record_content_hash != (
            cycle_substrate_context.world_model_record_content_hash
        ):
            issues.append("n4_owner_lever_wmr_binding_mismatch")
    return sorted(set(issues))


def _n4_capture_responses(
    organ_run: DesignGenerationOrganRun,
) -> list[dict[str, Any]]:
    """Persist exact gateway bytes needed by the existing replay client."""

    rows = [
        _n4_response_from_call_payload(call.model_dump(mode="json"))
        for call in organ_run.result.llm_calls
    ]
    if not rows:
        raise ValueError("education_n4_owner_capture_responses_missing")
    return rows


def _n4_capture_responses_from_journal(path: Path) -> list[dict[str, Any]]:
    """Load exact response bytes from one ignored, journal-first capture file."""

    if not path.is_file():
        raise ValueError("education_n4_live_capture_journal_missing")
    rows = [
        _n4_response_from_call_payload(json.loads(line))
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not rows:
        raise ValueError("education_n4_live_capture_journal_empty")
    return rows


def _n4_response_from_call_payload(call: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the exact legacy capture projection, with unqualified usage counters.

    Availability is not promised by this historical format. The shared replay
    intake treats its counts as unknown; new availability uses ReplayCaptureV3.
    """
    from tools.quality.validation.generation_replay_input import response_from_call_payload

    row = response_from_call_payload(call)
    row.pop("wall_seconds")
    row.pop("cache")
    row["error"].pop("request_id")
    row["usage"] = {
        name: int(call.get(name) or 0)
        for name in ("prompt_tokens", "completion_tokens", "total_tokens")
    }
    return row


def _n4_journal_call_wall_seconds(path: Path) -> float:
    """Return source-call wall time as excluded operational metadata."""

    total = 0.0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        payload = json.loads(line)
        total += max(0.0, float(payload.get("wall_seconds") or 0.0))
    return round(total, 6)


def _n4_call_evidence_rows(
    organ_run: DesignGenerationOrganRun,
) -> list[dict[str, Any]]:
    return [
        {
            "call_index": call.call_index,
            "role_hint": call.role_hint,
            "status": call.status,
            "model_id": call.model_id,
            "prompt_hash": call.prompt_hash,
            "raw_response_hash": _hash(call.raw_llm_response),
        }
        for call in organ_run.result.llm_calls
    ]


def _n4_call_journal_receipt(path: Path) -> dict[str, Any]:
    """Verify the local journal before projecting its stable evidence receipt."""

    if not path.is_file():
        raise ValueError("education_n4_live_capture_journal_missing")
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        payload = json.loads(line)
        raw_response = str(payload.get("raw_llm_response") or "")
        rows.append(
            {
                "call_index": int(payload.get("call_index") or 0),
                "role_hint": payload.get("role_hint"),
                "status": str(payload.get("status") or "success"),
                "model_id": str(payload.get("model_id") or ""),
                "prompt_hash": str(payload.get("prompt_hash") or ""),
                "raw_response_hash": _hash(raw_response),
            }
        )
    if not rows:
        raise ValueError("education_n4_live_capture_journal_empty")
    return {
        "status": "journaled_before_artifact_write",
        "journal_entry_count": len(rows),
        "call_evidence_rows": rows,
        "stable_journal_projection_content_hash": _hash(rows),
        "local_raw_journal_persistence": "local_only_ignored",
    }


def _n4_owner_capture_input_binding(
    problem: DesignProblem,
    cycle_substrate_context: CycleSubstrateContext,
) -> dict[str, Any]:
    """Project the complete owner-derived identity bound by one N4 capture."""

    return {
        "design_problem_ref": gy_content_hash(problem.model_dump(mode="json")),
        "domain": cycle_substrate_context.domain,
        "source_pack_content_hash": cycle_substrate_context.source_pack_content_hash,
        "substrate_input_content_hash": (cycle_substrate_context.substrate_input_content_hash),
        "cycle_substrate_context_content_hash": cycle_substrate_context.content_hash,
        "substrate_registry_content_hash": (
            cycle_substrate_context.substrate_registry_content_hash
        ),
        "selected_registry_entry_hashes": list(
            cycle_substrate_context.selected_registry_entry_hashes
        ),
        "world_model_record_id": (cycle_substrate_context.world_model_record.world_model_record_id),
        "world_model_record_content_hash": (
            cycle_substrate_context.world_model_record_content_hash
        ),
    }


def _n4_capture_call_evidence_rows(
    capture: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Project the call denominator recorded by one persisted capture."""

    return [
        {
            "call_index": int(response.get("call_index") or 0),
            "role_hint": response.get("role_hint"),
            "status": response.get("status"),
            "model_id": response.get("model_id"),
            "prompt_hash": response.get("prompt_hash"),
            "raw_response_hash": response.get("raw_response_hash"),
        }
        for response in _list_of_mappings(capture.get("responses"))
    ]


def _historical_n4_replay_receipt_issues(
    capture: Mapping[str, Any],
    *,
    problem: DesignProblem,
) -> list[str]:
    """Recompute the only allowed historical-prompt/current-prompt bridge."""

    issues: list[str] = []
    receipt = _mapping(capture.get("historical_replay_receipt"))
    if not receipt:
        return ["n4_owner_historical_replay_receipt_missing"]
    stable = {key: value for key, value in receipt.items() if key != "receipt_content_hash"}
    if receipt.get("receipt_content_hash") != _hash(stable):
        issues.append("n4_owner_historical_replay_receipt_hash_mismatch")
    if receipt.get("schema_version") != ("policyos.policy_design_case.gy_n10.n4_replay_receipt.v1"):
        issues.append("n4_owner_historical_replay_receipt_schema_mismatch")
    current_problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    if receipt.get("current_design_problem_ref") != current_problem_ref:
        issues.append("n4_owner_historical_replay_problem_ref_mismatch")
    if receipt.get("problem_semantic_projection") != (_problem_without_census_provenance(problem)):
        issues.append("n4_owner_historical_replay_problem_semantic_mismatch")
    changed_binding_fields = receipt.get("changed_binding_fields")
    allowed_binding_field_sets = {
        _LEGACY_HISTORICAL_N4_REPLAY_BINDING_FIELDS,
        _HISTORICAL_N4_REPLAY_BINDING_FIELDS,
    }
    if (
        not isinstance(changed_binding_fields, list)
        or changed_binding_fields != sorted(set(changed_binding_fields))
        or frozenset(changed_binding_fields) not in allowed_binding_field_sets
    ):
        issues.append("n4_owner_historical_replay_binding_fields_mismatch")
    historical_capture_hash = receipt.get("historical_capture_content_hash")
    historical_problem_ref = receipt.get("historical_design_problem_ref")
    if not isinstance(historical_capture_hash, str) or not re.fullmatch(
        r"sha256:[0-9a-f]{64}", historical_capture_hash
    ):
        issues.append("n4_owner_historical_capture_ref_invalid")
    if (
        not isinstance(historical_problem_ref, str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", historical_problem_ref)
        or historical_problem_ref == current_problem_ref
    ):
        issues.append("n4_owner_historical_problem_ref_invalid")

    historical_rows = _list_of_mappings(
        _mapping(capture.get("journal_receipt")).get("call_evidence_rows")
    )
    current_rows = _n4_capture_call_evidence_rows(capture)
    if len(historical_rows) != len(current_rows):
        issues.append("n4_owner_historical_replay_call_denominator_mismatch")
        return issues
    expected_rebindings: list[dict[str, Any]] = []
    stable_call_fields = (
        "call_index",
        "role_hint",
        "status",
        "model_id",
        "raw_response_hash",
    )
    for historical_row, current_row in zip(
        historical_rows,
        current_rows,
        strict=True,
    ):
        if any(historical_row.get(field) != current_row.get(field) for field in stable_call_fields):
            issues.append("n4_owner_historical_replay_call_identity_mismatch")
        expected_rebindings.append(
            {
                "call_index": current_row.get("call_index"),
                "role_hint": current_row.get("role_hint"),
                "raw_response_hash": current_row.get("raw_response_hash"),
                "historical_prompt_hash": historical_row.get("prompt_hash"),
                "replay_prompt_hash": current_row.get("prompt_hash"),
            }
        )
    if receipt.get("call_rebindings") != expected_rebindings:
        issues.append("n4_owner_historical_replay_call_binding_mismatch")
    if not any(
        row["historical_prompt_hash"] != row["replay_prompt_hash"] for row in expected_rebindings
    ):
        issues.append("n4_owner_historical_replay_prompt_drift_missing")
    return sorted(set(issues))


def _n4_owner_capture_issues(
    capture: Mapping[str, Any],
    *,
    problem: DesignProblem,
    cycle_substrate_context: CycleSubstrateContext,
    expected_context_content_hash: str | None = None,
) -> list[str]:
    """Return every capture-integrity and current-owner binding issue."""

    issues: list[str] = []
    recorded_hash = str(capture.get("recording_content_hash") or "")
    computed_hash = _hash(
        {key: value for key, value in capture.items() if key != "recording_content_hash"}
    )
    if recorded_hash != computed_hash:
        issues.append("n4_owner_capture_content_hash_mismatch")
    binding = _mapping(capture.get("input_binding"))
    expected_binding = _n4_owner_capture_input_binding(
        problem,
        cycle_substrate_context,
    )
    if expected_context_content_hash is not None:
        expected_binding["cycle_substrate_context_content_hash"] = expected_context_content_hash
    if binding != expected_binding:
        issues.append("n4_owner_capture_input_binding_mismatch")
    responses = _list_of_mappings(capture.get("responses"))
    if not responses:
        issues.append("n4_owner_capture_responses_missing")
    for response in responses:
        raw_response = response.get("raw_response")
        if not isinstance(raw_response, str) or response.get("raw_response_hash") != _hash(
            raw_response
        ):
            issues.append("n4_owner_capture_raw_response_hash_mismatch")
        if response.get("raw_llm_response") != raw_response:
            issues.append("n4_owner_capture_raw_response_alias_mismatch")
    projection = _mapping(capture.get("owner_result_projection"))
    issues.extend(
        _n4_owner_projection_issues(
            projection,
            cycle_substrate_context=cycle_substrate_context,
        )
    )
    response_prompt_hashes = [str(response.get("prompt_hash") or "") for response in responses]
    if response_prompt_hashes != _list_of_strings(projection.get("exact_call_prompt_hashes")):
        issues.append("n4_owner_capture_prompt_hash_denominator_mismatch")
    response_raw_hashes = [str(response.get("raw_response_hash") or "") for response in responses]
    if response_raw_hashes != _list_of_strings(projection.get("raw_response_hashes")):
        issues.append("n4_owner_capture_response_denominator_mismatch")
    journal = _mapping(capture.get("journal_receipt"))
    if (
        journal.get("status") != "journaled_before_artifact_write"
        or int(journal.get("journal_entry_count") or 0) != len(responses)
        or journal.get("stable_journal_projection_content_hash")
        != _hash(_list_of_mappings(journal.get("call_evidence_rows")))
    ):
        issues.append("n4_owner_capture_journal_receipt_invalid")
    journal_rows = _list_of_mappings(journal.get("call_evidence_rows"))
    current_rows = _n4_capture_call_evidence_rows(capture)
    replay_receipt = _mapping(capture.get("historical_replay_receipt"))
    if capture.get("recording_source") == _HISTORICAL_N4_RECORDING_SOURCE:
        issues.extend(
            _historical_n4_replay_receipt_issues(
                capture,
                problem=problem,
            )
        )
    elif replay_receipt:
        issues.append("n4_owner_historical_replay_receipt_unexpected")
    elif journal_rows != current_rows:
        issues.append("n4_owner_capture_journal_prompt_binding_mismatch")
    try:
        EffectiveGenerationRuntimeConfig.model_validate(projection.get("effective_runtime_config"))
    except ValueError:
        issues.append("n4_owner_capture_effective_config_invalid")
    return sorted(set(issues))


def _historical_n4_owner_capture_issues(
    root: Path,
    *,
    bundle: Mapping[str, Any],
    capture: Mapping[str, Any],
    problem: DesignProblem,
) -> list[str]:
    """Validate frozen N4 bytes against their trace, not the current L6 identity."""

    trace = _mapping(bundle.get("cycle_trace"))
    pack = _mapping(bundle.get("pack"))
    trace_issues: list[dict[str, Any]] = []
    _validate_artifact_hash(trace, "trace_content_hash", trace_issues)
    issues = [
        "n4_owner_historical_trace_invalid:" + str(issue.get("code") or "unknown")
        for issue in trace_issues
    ]
    trace_hash = str(trace.get("trace_content_hash") or "")
    if pack.get("cycle_trace_content_hash") != trace_hash:
        issues.append("n4_owner_historical_trace_pack_ref_mismatch")
    context_hash = str(trace.get("cycle_substrate_context_content_hash") or "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", context_hash):
        issues.append("n4_owner_historical_context_hash_invalid")
    if issues:
        return sorted(set(issues))

    historical_context = _build_historical_replay_cycle_substrate_context(
        root,
        bundle=bundle,
        design_problem=problem,
    )
    return _n4_owner_capture_issues(
        capture,
        problem=problem,
        cycle_substrate_context=historical_context,
        expected_context_content_hash=context_hash,
    )


def _require_valid_n4_owner_capture(
    capture: Mapping[str, Any],
    *,
    problem: DesignProblem,
    cycle_substrate_context: CycleSubstrateContext,
) -> None:
    """Fail closed on tampered bytes, repointed inputs, or an unusable owner result."""

    issues = _n4_owner_capture_issues(
        capture,
        problem=problem,
        cycle_substrate_context=cycle_substrate_context,
    )
    if issues:
        raise ValueError("education_n4_owner_capture_invalid:" + ",".join(sorted(set(issues))))


@contextmanager
def _n4_recorded_runtime_environment(
    capture: Mapping[str, Any],
) -> Iterator[None]:
    """Replay under the effective inputs emitted by the original owner run."""

    projection = _mapping(capture.get("owner_result_projection"))
    config = EffectiveGenerationRuntimeConfig.model_validate(
        projection.get("effective_runtime_config")
    )
    expected = _recorded_runtime_environment_values(config)
    extras = _mapping(capture.get("effective_runtime_environment"))
    for key in (
        "POLISYOS_CRITIC_LLM_RETRIES",
        "POLISYOS_FORMALIZER_SCHEMA_HEALING_MODE",
    ):
        value = extras.get(key)
        if not isinstance(value, str) or not value:
            raise ValueError("education_n4_owner_capture_effective_config_missing:" + key)
        expected[key] = value
    with _temporary_environment(expected):
        yield


@contextmanager
def _temporary_environment(values: Mapping[str, str]) -> Iterator[None]:
    """Apply one serial runtime envelope and restore every touched key exactly."""

    missing = object()
    previous: dict[str, object] = {key: os.environ.get(key, missing) for key in values}
    try:
        os.environ.update({str(key): str(value) for key, value in values.items()})
        yield
    finally:
        for key, value in previous.items():
            if value is missing:
                os.environ.pop(key, None)
            else:
                os.environ[key] = str(value)


def _cycle_stage_attempts(
    *,
    run_result: GenerationCycleRun,
    organ_run: DesignGenerationOrganRun,
    cycle_substrate_context: CycleSubstrateContext,
    n4_owner_capture: Mapping[str, Any],
) -> dict[str, Any]:
    """Bind live N4/L6/N5 objects to the independently typed N6 terminal."""

    if not run_result.cycles:
        raise ValueError("education_cycle_terminal_missing")
    cycle = run_result.cycles[0]
    projection = _n4_owner_result_projection(organ_run)
    dispositions = _list_of_mappings(projection.get("grounding_dispositions"))
    selected = next(
        (
            disposition
            for disposition in dispositions
            if str(disposition.get("proposal_id") or "") == cycle.selected_candidate_ref
        ),
        None,
    )
    if selected is None:
        raise ValueError("education_cycle_selected_disposition_missing")
    resolution = InterventionLeverRefusal.model_validate(_mapping(selected.get("lever_resolution")))
    summary = next(
        (
            item
            for item in run_result.candidate_summaries
            if item.candidate_id == cycle.selected_candidate_ref
        ),
        None,
    )
    if summary is None:
        raise ValueError("education_cycle_selected_summary_missing")
    world_model_record = cycle.simulation.world_model_record
    identity_reused = world_model_record is cycle_substrate_context.world_model_record
    disposition_kind = str(selected.get("disposition") or "")
    expected_terminal = expected_cycle_terminal_for_disposition(disposition_kind)
    if cycle.terminal_kind != expected_terminal:
        raise ValueError("education_cycle_terminal_disposition_mismatch")
    proposed = _list_of_mappings(projection.get("proposed_interventions"))
    stage_attempts = {
        "generation": {
            "attempted": True,
            "owner": (
                "polisyos.runtime.quality.design_generation."
                "generate_design_candidate_bundle_under_a"
            ),
            "generation_channel": summary.generation_channel,
            "owner_status": projection.get("status"),
            "prompt_slice_content_hash": projection.get("lever_space_prompt_slice_content_hash"),
            "prompt_slice_operator_kinds": _list_of_strings(
                projection.get("prompt_slice_operator_kinds")
            ),
            "proposed_operator_kinds": [str(row.get("operator_kind") or "") for row in proposed],
            "proposed_raw_candidate_hashes": [
                str(row.get("raw_candidate_hash") or "") for row in proposed
            ],
            "lever_source_hash": (cycle_substrate_context.substrate_input_content_hash),
            "exact_formalizer_input_hashes": _list_of_strings(
                projection.get("exact_formalizer_input_hashes")
            ),
            "n4_owner_capture_content_hash": n4_owner_capture.get("recording_content_hash"),
        },
        "grounding": {
            "attempted": True,
            "owner": "polisyos.runtime.quality.generation_cycle.PolicyGroundingPort",
            "proposal_id": cycle.selected_candidate_ref,
            "raw_candidate_hash": selected.get("raw_candidate_hash"),
            "disposition": disposition_kind,
            "grounding_source": cycle.grounding.grounding_source,
            "grounding_status": cycle.grounding.status,
            "candidate_entry_content_hash": (resolution.candidate_entry_content_hash),
            "selected_registry_entry_hash": (resolution.selected_registry_entry_hash),
            "lever_resolution_content_hash": resolution.content_hash,
            "lever_resolution_status": resolution.status,
            "lever_resolution_reason_code": resolution.reason_code,
            "substrate_input_content_hash": (resolution.substrate_input_content_hash),
            "context_binding_hash": resolution.context_binding_hash,
            "world_model_record_content_hash": (resolution.world_model_record_content_hash),
        },
        "world_model": {
            "attempted": True,
            "owner": (
                "polisyos.runtime.quality.generation_cycle._build_boundary_world_model_record"
            ),
            "object_identity_reused": identity_reused,
            "world_model_record_id": (
                cycle_substrate_context.world_model_record.world_model_record_id
            ),
            "world_model_record_content_hash": (
                cycle_substrate_context.world_model_record_content_hash
            ),
            "context_binding_hash": cycle_substrate_context.context_binding_hash,
            "substrate_registry_content_hash": (
                cycle_substrate_context.substrate_registry_content_hash
            ),
            "selected_registry_entry_hashes": list(
                cycle_substrate_context.selected_registry_entry_hashes
            ),
            "simulation_status": cycle.simulation.status,
        },
        "cycle_terminal": {
            "terminal_kind": cycle.terminal_kind,
            "terminal_status": run_result.terminal_status,
            "evidence_kind": "real_n4_cgf_disposition",
            "decision_grade": "blocked",
            "promotion_status": run_result.promotion_port.status,
        },
    }
    stage_attempts["world_model"]["identity_evidence_kind"] = (
        _recompute_stage_world_identity_evidence(
            stage_attempts,
            cycle_trace={
                "substrate_input_content_hash": (
                    cycle_substrate_context.substrate_input_content_hash
                ),
                "world_model_record_content_hash": (
                    cycle_substrate_context.world_model_record_content_hash
                ),
            },
        )
    )
    return stage_attempts


def expected_cycle_terminal_for_disposition(disposition: str) -> str:
    """Return N6's routed terminal implied by one canonical N4 disposition."""

    if disposition in {
        "novel_cg3",
        "non_binding_abstain",
        "unknown_blocked",
        "veto_false_analog",
    }:
        return SearchTerminalKind.ACQUISITION_REQUIRED.value
    if disposition == "shadow_bound":
        return SearchTerminalKind.GROUNDED_ABSTENTION.value
    raise ValueError("education_cycle_unknown_grounding_disposition:" + disposition)


def _recompute_stage_world_identity_evidence(
    stage_attempts: Mapping[str, Any],
    *,
    cycle_trace: Mapping[str, Any],
) -> str:
    """Resolve the live witness that binds one Stage-1 attempt to its WMR.

    A bindable candidate may prove the bridge by exact simulation-object reuse.
    A candidate-unbound lever cannot honestly enter N5; in that case the strict
    L6 refusal proves the same world boundary by content-binding the candidate,
    selected registry entry, substrate input, context, and WMR.  The recorded
    evidence-kind label is deliberately ignored and recomputed here.
    """

    grounding = _mapping(stage_attempts.get("grounding"))
    world = _mapping(stage_attempts.get("world_model"))
    trace_wmr_hash = cycle_trace.get("world_model_record_content_hash")
    trace_input_hash = cycle_trace.get("substrate_input_content_hash")
    grounding_wmr_hash = grounding.get("world_model_record_content_hash")
    world_wmr_hash = world.get("world_model_record_content_hash")
    grounding_context_hash = grounding.get("context_binding_hash")
    world_context_hash = world.get("context_binding_hash")
    selected_registry_hash = grounding.get("selected_registry_entry_hash")
    world_selected_hashes = set(_list_of_strings(world.get("selected_registry_entry_hashes")))
    sha256_values = (
        trace_wmr_hash,
        trace_input_hash,
        grounding_wmr_hash,
        world_wmr_hash,
        grounding_context_hash,
        world_context_hash,
        selected_registry_hash,
        grounding.get("lever_resolution_content_hash"),
    )
    if any(
        not isinstance(value, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None
        for value in sha256_values
    ):
        return "unresolved"
    if not (
        trace_wmr_hash == grounding_wmr_hash == world_wmr_hash
        and trace_input_hash == grounding.get("substrate_input_content_hash")
        and grounding_context_hash == world_context_hash
        and selected_registry_hash in world_selected_hashes
    ):
        return "unresolved"
    if world.get("object_identity_reused") is True:
        return "simulation_object_identity"
    if (
        world.get("object_identity_reused") is False
        and grounding.get("lever_resolution_status") == "candidate_unbound"
        and grounding.get("disposition")
        in {
            "novel_cg3",
            "non_binding_abstain",
            "unknown_blocked",
            "veto_false_analog",
        }
        and world.get("simulation_status") == "simulation_blocked"
    ):
        return "grounding_candidate_unbound_resolution"
    return "unresolved"


@lru_cache(maxsize=4)
def _historical_n10a_cycle_trace_json(repo_root: str) -> str:
    root = Path(repo_root)
    git_prefix = _git(root, "rev-parse", "--show-prefix")
    historical_path = f"{git_prefix}{CYCLE_TRACE_OUTPUT}" if git_prefix else CYCLE_TRACE_OUTPUT
    return _git(root, "show", f"{N10A_PROOF_HEAD_COMMIT}:{historical_path}")


def load_committed_baseline(root: Path) -> dict[str, Any]:
    """Load and hash-verify the immutable N10a cycle-entry baseline."""

    payload = json.loads(_historical_n10a_cycle_trace_json(root.resolve().as_posix()))
    issues: list[dict[str, Any]] = []
    _validate_artifact_hash(payload, "trace_content_hash", issues)
    if issues:
        raise ValueError("education_cycle_baseline_hash_invalid")
    return payload


def recompute_baseline_diff(
    trace: Mapping[str, Any],
    baseline: Mapping[str, Any],
) -> dict[str, Any]:
    """Measure movement from the committed a_spec_gap grounding baseline."""

    baseline_cycles = _list_of_mappings(
        _mapping(baseline.get("generation_cycle_run")).get("cycles")
    )
    baseline_terminal = (
        str(baseline_cycles[0].get("terminal_kind") or "") if baseline_cycles else "missing"
    )
    stages = _mapping(trace.get("stage_attempts"))
    generation = _mapping(stages.get("generation"))
    grounding = _mapping(stages.get("grounding"))
    terminal = _mapping(stages.get("cycle_terminal"))
    current_terminal = str(terminal.get("terminal_kind") or "")
    movement = {
        "generation_used_real_n4_owner": (
            generation.get("generation_channel") == "n4_owner"
            and bool(_list_of_strings(generation.get("proposed_operator_kinds")))
        ),
        "grounding_received_real_disposition": (
            grounding.get("attempted") is True
            and str(grounding.get("disposition") or "")
            in {
                "novel_cg3",
                "non_binding_abstain",
                "unknown_blocked",
                "veto_false_analog",
            }
            and str(grounding.get("lever_resolution_content_hash") or "").startswith("sha256:")
        ),
        "world_model_received_content_bound_context": (
            _recompute_stage_world_identity_evidence(
                stages,
                cycle_trace=trace,
            )
            != "unresolved"
        ),
        "terminal_moved_beyond_spec_gap": (
            baseline_terminal == SearchTerminalKind.A_SPEC_GAP.value
            and current_terminal != SearchTerminalKind.A_SPEC_GAP.value
            and bool(current_terminal)
        ),
    }
    return {
        "baseline_trace_content_hash": baseline.get("trace_content_hash"),
        "baseline_terminal_kind": baseline_terminal,
        "current_terminal_kind": current_terminal,
        "movement": movement,
        "materially_deeper": all(movement.values()),
    }


def _stage_1_gap_triage(
    stage_attempts: Mapping[str, Any],
    *,
    cycle_trace: Mapping[str, Any],
    n8_transport_evidence: Mapping[str, Any],
    n6_validation_evidence: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Close only bridges witnessed behaviorally by this Stage-1 run."""

    generation = _mapping(stage_attempts.get("generation"))
    grounding = _mapping(stage_attempts.get("grounding"))
    world = _mapping(stage_attempts.get("world_model"))
    closed = {
        "s0_to_n4_l6_bridge_missing": {
            "closed": (
                generation.get("generation_channel") == "n4_owner"
                and bool(generation.get("prompt_slice_content_hash"))
                and bool(_list_of_strings(generation.get("proposed_operator_kinds")))
            ),
            "receipt_ref": generation.get("n4_owner_capture_content_hash"),
        },
        "s0_to_n5_wmr_bridge_missing": {
            "closed": (
                _recompute_stage_world_identity_evidence(
                    stage_attempts,
                    cycle_trace=cycle_trace,
                )
                != "unresolved"
            ),
            "receipt_ref": world.get("world_model_record_content_hash"),
        },
        "s0_to_l6_world_slot_bridge_missing": {
            "closed": bool(grounding.get("lever_resolution_content_hash")),
            "receipt_ref": grounding.get("lever_resolution_content_hash"),
        },
        "n8_transport_tuple_hardcode": {
            "closed": n8_transport_evidence.get("closed") is True,
            "receipt_ref": n8_transport_evidence.get("receipt_ref"),
            "residual_reason": n8_transport_evidence.get("reason_code"),
        },
        "n6_single_terminal_validation_gap": {
            "closed": n6_validation_evidence.get("closed") is True,
            "receipt_ref": n6_validation_evidence.get("receipt_ref"),
            "residual_reason": n6_validation_evidence.get("reason_code"),
        },
    }
    rows: list[dict[str, Any]] = []
    for gap_id in GAP_WITNESS_SPECS:
        bridge = closed.get(gap_id)
        if bridge is not None:
            rows.append(
                {
                    "gap_id": gap_id,
                    "status": "closed" if bridge["closed"] else "typed_residual",
                    "disposition": (
                        "closed_by_live_behavioral_receipt"
                        if bridge["closed"]
                        else bridge.get("residual_reason") or "receipt_missing_fail_closed"
                    ),
                    "receipt_ref": bridge["receipt_ref"],
                }
            )
            continue
        residual_reason = {
            "owner_registration_derivation_missing": (
                "N7 owner-registration derivation is acquisition infrastructure."
            ),
            "journal_raw_evidence_persistence_missing": (
                "N7 durable raw-evidence persistence is acquisition infrastructure."
            ),
        }[gap_id]
        rows.append(
            {
                "gap_id": gap_id,
                "status": "typed_residual",
                "disposition": residual_reason,
                "receipt_ref": None,
            }
        )
    return rows


def _n6_single_terminal_gap_closure(
    run: GenerationCycleRun,
    *,
    comparison_plan: GyComparisonProjectionPlan,
) -> dict[str, Any]:
    """Prove N6 accepts one coherent terminal by invoking its live validator."""

    validation_issues = list(validate_generation_cycle_run(run))
    cycle_count = len(run.cycles)
    terminal_kind = run.cycles[0].terminal_kind if cycle_count == 1 else None
    run_comparison_content_hash = _n6_comparison_content_hash(
        run.model_dump(mode="json"),
        comparison_plan,
    )
    receipt_payload = {
        "run_content_hash": run_comparison_content_hash,
        "cycle_count": cycle_count,
        "terminal_kind": terminal_kind,
        "validation_issues": validation_issues,
    }
    closed = cycle_count == 1 and not validation_issues
    return {
        **receipt_payload,
        "closed": closed,
        "reason_code": (
            "n6_coherent_single_terminal_accepted"
            if closed
            else "n6_single_terminal_validation_not_proven"
        ),
        "receipt_ref": _hash(receipt_payload),
    }


def _normalize_n6_run_payload(payload: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Separate N6 operational fields through the canonical GY hash owner."""

    normalized = copy.deepcopy(dict(payload))
    cycle_metrics: list[dict[str, Any]] = []
    cycles = _list_of_mappings(normalized.get("cycles"))
    for index, cycle in enumerate(cycles):
        value_port = _mapping(cycle.get("value_port"))
        if "wall_time_ms" in value_port and is_gy_content_hash_excluded_field("wall_time_ms"):
            cycle_metrics.append(
                {"cycle_index": index, "value_port_wall_time_ms": value_port["wall_time_ms"]}
            )
            value_port["wall_time_ms"] = 0.0
            cycle["value_port"] = value_port
    normalized["cycles"] = cycles
    top_level_value_port = _mapping(normalized.get("value_port"))
    top_level_metric = top_level_value_port.get("wall_time_ms")
    if "wall_time_ms" in top_level_value_port and is_gy_content_hash_excluded_field("wall_time_ms"):
        top_level_value_port["wall_time_ms"] = 0.0
        normalized["value_port"] = top_level_value_port
    return normalized, {
        "cycle_value_port_wall_time_ms": cycle_metrics,
        "aggregate_value_port_wall_time_ms": top_level_metric,
    }


def _build_gap_report(
    root: Path,
    facts: Mapping[str, Any],
    cycle_trace: Mapping[str, Any],
    *,
    expected_source_freeze: str | None = None,
) -> dict[str, Any]:
    seam_witnesses = {
        gap_id: _resolve_gap_witness(root, spec) for gap_id, spec in GAP_WITNESS_SPECS.items()
    }
    positive_writable = [
        row
        for row in _list_of_mappings(_mapping(facts.get("l6_owner")).get("writability_attempts"))
        if row.get("status") == "owner_writable"
    ]
    n7_attempt = _mapping(facts.get("n7_attempt"))
    registration_witness = seam_witnesses["owner_registration_derivation_missing"]
    n8_comparator = _first_vertical_comparator(root)
    n8_transport_evidence = _n8_transport_gap_closure_from_root(
        root,
        expected_education_covariates=tuple(
            sorted(
                str(row.get("canonical_var") or "")
                for row in _list_of_mappings(facts.get("covariate_rows"))
                if row.get("canonical_var")
            )
        ),
        expected_source_freeze=expected_source_freeze,
    )
    gaps = [
        {
            "gap_id": "s0_to_l6_world_slot_bridge_missing",
            "capability_label": "bridge_missing",
            "blocking_seam": "L2 candidate intervention concepts do not resolve through the real L6 knob owner.",
            "owner_evidence": {
                "l6_bundle_content_hash": _mapping(facts.get("l6_owner")).get(
                    "bundle_content_hash"
                ),
                "writability_attempts": _mapping(facts.get("l6_owner")).get("writability_attempts"),
                "positive_writable_count": len(positive_writable),
                "seam_witness": seam_witnesses["s0_to_l6_world_slot_bridge_missing"],
            },
            "acquisition_required": {
                "status": "unrunnable_without_engine_bridge",
                "cost_usd": None,
                "cost_basis": "N7 has no owner-derived L2/L3-to-L6 world-slot capture route.",
            },
        },
        {
            "gap_id": "owner_registration_derivation_missing",
            "capability_label": "artifact_missing",
            "blocking_seam": (
                "N7's real owner receipt is journaled, but its projected registration is not "
                "rederived from the captured domain-owner measurements."
            ),
            "owner_evidence": {
                "seam_witness": registration_witness,
                "direct_persist_substrate_registry_call": (
                    "persist_substrate_registry" in registration_witness["observed_call_names"]
                ),
                "direct_persist_acquisition_receipt_call": (
                    "persist_acquisition_receipt" in registration_witness["observed_call_names"]
                ),
                "live_n7_receipt_content_hash": n7_attempt.get("receipt_content_hash"),
                "live_n7_attempt_status": n7_attempt.get("attempt_status"),
                "live_n7_pack_entry_rejection_reason": n7_attempt.get(
                    "pack_entry_rejection_reason"
                ),
                "live_n7_raw_response_hash_checks": n7_attempt.get("raw_response_hash_checks"),
            },
            "acquisition_required": {
                "status": "unrunnable_without_owner_capture_persistence",
                "cost_usd": None,
                "cost_basis": "No N7 owner endpoint rederives registration measures from L2/L3 rows.",
            },
        },
        {
            "gap_id": "journal_raw_evidence_persistence_missing",
            "capability_label": "artifact_missing",
            "blocking_seam": (
                "The live N7 receipt carries a journal-first entry and raw-response hash, but "
                "the existing owner exposes no durable journal/CAS artifact for later S0/L6 use."
            ),
            "owner_evidence": {
                "receipt_content_hash": n7_attempt.get("receipt_content_hash"),
                "journal_persistence_status": n7_attempt.get("journal_persistence_status"),
                "journal_entries": _mapping(n7_attempt.get("receipt_content")).get(
                    "journal_entries"
                ),
                "seam_witness": seam_witnesses["journal_raw_evidence_persistence_missing"],
            },
        },
        {
            "gap_id": "s0_to_n4_l6_bridge_missing",
            "capability_label": "consumer_missing",
            "blocking_seam": "N4 loads its fixed L6 substrate instead of a persisted second-domain S0 entry.",
            "owner_evidence": {
                "seam_witness": seam_witnesses["s0_to_n4_l6_bridge_missing"],
            },
        },
        {
            "gap_id": "s0_to_n5_wmr_bridge_missing",
            "capability_label": "consumer_missing",
            "blocking_seam": "Default N6/N5 rebuilds the boundary registry and remains first-vertical scoped.",
            "owner_evidence": {
                "seam_witness": seam_witnesses["s0_to_n5_wmr_bridge_missing"],
            },
        },
        {
            "gap_id": "n8_transport_tuple_hardcode",
            "capability_label": "consumer_missing",
            "blocking_seam": "N8 still consumes first-vertical transport covariates rather than pack data.",
            "owner_evidence": {
                "first_vertical_transport_covariates": n8_comparator["transport_covariates"],
                "first_vertical_method_family": n8_comparator["method_family"],
                "seam_witness": seam_witnesses["n8_transport_tuple_hardcode"],
            },
        },
        {
            "gap_id": "n6_single_terminal_validation_gap",
            "capability_label": "semantic_test_missing",
            "blocking_seam": "A typed one-cycle terminal reaches N6 but its validator requires a positive two-cycle denominator.",
            "owner_evidence": {
                "trace_content_hash": cycle_trace["trace_content_hash"],
                "n6_validation_issues": cycle_trace["n6_validation_issues"],
                "seam_witness": seam_witnesses["n6_single_terminal_validation_gap"],
            },
        },
    ]
    trace_triage = {
        str(item.get("gap_id") or ""): item
        for item in _list_of_mappings(cycle_trace.get("gap_triage"))
    }
    stage_attempts = _mapping(cycle_trace.get("stage_attempts"))
    n6_validation_evidence = _n6_single_terminal_gap_closure(
        GenerationCycleRun.model_validate(_mapping(cycle_trace.get("generation_cycle_run"))),
        comparison_plan=_cycle_trace_plan_from_manifest(cycle_trace).relative_to(
            ("generation_cycle_run",)
        ),
    )
    stage_receipts = {
        "s0_to_n4_l6_bridge_missing": _mapping(stage_attempts.get("generation")),
        "s0_to_n5_wmr_bridge_missing": _mapping(stage_attempts.get("world_model")),
        "s0_to_l6_world_slot_bridge_missing": _mapping(stage_attempts.get("grounding")),
        "n8_transport_tuple_hardcode": n8_transport_evidence,
        "n6_single_terminal_validation_gap": n6_validation_evidence,
    }
    for gap in gaps:
        gap_id = str(gap.get("gap_id") or "")
        triage = _mapping(trace_triage.get(gap_id))
        gap["status"] = triage.get("status") or "typed_residual"
        gap["disposition"] = triage.get("disposition") or "untriaged_fail_closed"
        if gap["status"] == "closed":
            gap["capability_label"] = "closed"
            gap["blocking_seam"] = "Closed by a live content-bound behavioral receipt."
            gap.pop("acquisition_required", None)
            owner_evidence = _mapping(gap.get("owner_evidence"))
            receipt_key = {
                "n8_transport_tuple_hardcode": "stage_2_behavioral_receipt",
                "n6_single_terminal_validation_gap": "stage_3_behavioral_receipt",
            }.get(gap_id, "stage_1_behavioral_receipt")
            owner_evidence[receipt_key] = stage_receipts[gap_id]
            gap["owner_evidence"] = owner_evidence
    hashed = [_with_content_hash(gap, "gap_content_hash") for gap in gaps]
    payload = {
        "schema_version": SCHEMA_VERSION,
        "artifact_kind": "policy_design_case.gy_n10a.free_grow_gap_report",
        "rule_version": RULE_VERSION,
        "producer": PRODUCER,
        "status": "cycle_blocking_bridges_closed_with_typed_residuals",
        "gaps": hashed,
    }
    return _with_content_hash(payload, "gap_report_content_hash")


def second_domain_substrate_input_content_hash(pack: Mapping[str, Any]) -> str:
    """Hash only stable owner inputs available before cycle/gap production."""

    components = _mapping(pack.get("components"))
    owner_queries = _mapping(pack.get("owner_query_results"))
    registry = _mapping(components.get("substrate_registry"))
    writability = _mapping(components.get("owner_writability"))
    transport = _mapping(components.get("transport_context"))
    query_bindings = {}
    for query_id in (
        "l1_selected_entry_details",
        "l2_selected_levers",
        "l2_exact_domain_measure_names",
        "l1_selected_context_profiles",
    ):
        query = _mapping(owner_queries.get(query_id))
        query_bindings[query_id] = {
            "query_id": query.get("query_id"),
            "query_content_hash": query.get("query_content_hash"),
            "response_content_hash": query.get("response_content_hash"),
        }
    return _hash(
        {
            "selected_domain": pack.get("selected_domain"),
            "substrate_registry": {
                "content_hash": registry.get("content_hash"),
                "substrate_version_id": registry.get("substrate_version_id"),
                "selected_entry_hashes": sorted(
                    _list_of_strings(registry.get("selected_entry_hashes"))
                ),
                "selection_evidence": registry.get("selection_evidence"),
            },
            "lever_entries": _list_of_mappings(
                _mapping(components.get("lever_vocabulary")).get("entries")
            ),
            "outcome_entries": _list_of_mappings(
                _mapping(components.get("outcomes")).get("entries")
            ),
            "transport_context": {
                "status": transport.get("status"),
                "covariates": _list_of_mappings(transport.get("covariates")),
                "source_context": _mapping(transport.get("source_context")),
                "target_context": _mapping(transport.get("target_context")),
            },
            "l6_owner": {
                "bundle_content_hash": writability.get("l6_bundle_content_hash"),
                "attempts": _list_of_mappings(writability.get("attempts")),
            },
            "owner_query_bindings": query_bindings,
        }
    )


def project_second_domain_cycle_substrate_context(
    bundle: Mapping[str, Any],
    *,
    repo_root: Path,
    design_problem: DesignProblem,
    world_model_record: WorldModelRecord,
    intervention_substrate: InterventionSubstrateBundle | None = None,
) -> CycleSubstrateContext:
    """Project a verified frozen pack into the runtime intake contract.

    This checker-side adapter is deliberately object-in/object-out. It may
    validate committed evidence, but it cannot build a world record from a pack
    filename or treat registry-shaped JSON as runtime authority.
    """

    return _project_second_domain_cycle_substrate_context(
        bundle,
        repo_root=repo_root,
        design_problem=design_problem,
        world_model_record=world_model_record,
        intervention_substrate=intervention_substrate,
        rederive_current_owner=True,
    )


def _project_second_domain_cycle_substrate_context(
    bundle: Mapping[str, Any],
    *,
    repo_root: Path,
    design_problem: DesignProblem,
    world_model_record: WorldModelRecord,
    intervention_substrate: InterventionSubstrateBundle | None,
    rederive_current_owner: bool,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> CycleSubstrateContext:
    """Project current or exact historical bytes without conflating their authority."""

    root = repo_root.resolve()
    census = _mapping(bundle.get("census"))
    pack = _mapping(bundle.get("pack"))
    issues: list[dict[str, Any]] = []
    _validate_artifact_hash(pack, "manifest_content_hash", issues)
    _validate_cycle_substrate_registry(
        root,
        census,
        pack,
        issues,
        rederive_current_owner=rederive_current_owner,
        source_context=source_context,
    )
    _validate_owner_derived_entries(census, pack, issues)
    if issues:
        codes = sorted({str(issue.get("code") or "unknown") for issue in issues})
        raise ValueError("cycle_substrate_pack_invalid:" + ",".join(codes))

    if not second_domain_pack_supports_design_problem(bundle, design_problem):
        raise ValueError("cycle_substrate_problem_owner_evidence_unresolved")
    domain = design_problem.domain
    WorldModelRecord.model_validate(world_model_record.model_dump(mode="python"))
    if world_model_record.region_or_jurisdiction != design_problem.jurisdiction_time.region:
        raise ValueError("cycle_substrate_problem_world_mismatch")

    components = _mapping(pack.get("components"))
    owner_queries = _mapping(pack.get("owner_query_results"))
    registry_owner = _mapping(owner_queries.get("s0_registry"))
    registry = SubstrateRegistry.model_validate(registry_owner.get("registry_payload"))
    selected_hashes = tuple(
        _list_of_strings(
            _mapping(components.get("substrate_registry")).get("selected_entry_hashes")
        )
    )
    addressing = _mapping(pack.get("content_addressing"))
    historical_pack_hash = str(addressing.get("historical_source_pack_content_hash") or "")
    substrate_input_hash = str(addressing.get("substrate_input_content_hash") or "")
    if substrate_input_hash != second_domain_substrate_input_content_hash(pack):
        raise ValueError("cycle_substrate_input_content_hash_mismatch")
    if intervention_substrate is not None:
        expected_l6_hash = _mapping(components.get("owner_writability")).get(
            "l6_bundle_content_hash"
        )
        if intervention_substrate.content_hash != expected_l6_hash:
            raise ValueError("cycle_substrate_l6_bundle_content_mismatch")

    design_problem_ref = gy_content_hash(design_problem.model_dump(mode="json"))
    context_binding_hash = cycle_substrate_context_binding_hash(
        design_problem_ref=design_problem_ref,
        domain=domain,
        substrate_input_content_hash=substrate_input_hash,
        substrate_registry_content_hash=registry.content_hash,
        world_model_record_id=world_model_record.world_model_record_id,
        world_model_record_content_hash=world_model_record.content_hash,
        world_model_record_authority_status=world_model_record.authority_status,
        selected_registry_entry_hashes=selected_hashes,
    )

    candidates: list[CandidateLeverEvidence] = []
    for row in _list_of_mappings(_mapping(components.get("lever_vocabulary")).get("entries")):
        owner_evidence = _mapping(row.get("owner_evidence"))
        candidates.append(
            CandidateLeverEvidence(
                lever_id=str(row.get("lever_id") or ""),
                instrument=str(row.get("instrument") or ""),
                target_concept=str(row.get("target_concept") or ""),
                status=str(row.get("status") or ""),
                entry_content_hash=str(row.get("entry_content_hash") or ""),
                substrate_input_content_hash=substrate_input_hash,
                selected_registry_entry_hash=str(row.get("selected_registry_entry_hash") or ""),
                context_binding_hash=context_binding_hash,
                source_refs=(
                    str(
                        _mapping(
                            _mapping(components.get("substrate_registry")).get("selection_evidence")
                        ).get("owner_query_source_ref")
                        or ""
                    ),
                    (
                        "owner-query://"
                        + str(owner_evidence.get("query_id") or "unresolved")
                        + "/"
                        + str(owner_evidence.get("source_row_content_hash") or "unresolved")
                    ),
                ),
            )
        )

    transport_component = _mapping(components.get("transport_context"))
    source_profile = _mapping(transport_component.get("source_context"))
    target_profile = _mapping(transport_component.get("target_context"))
    source_rows = {
        str(row.get("canonical_var") or ""): row
        for row in _list_of_mappings(source_profile.get("covariates"))
    }
    target_rows = {
        str(row.get("canonical_var") or ""): row
        for row in _list_of_mappings(target_profile.get("covariates"))
    }
    covariate_names = tuple(
        str(row.get("canonical_var") or "")
        for row in _list_of_mappings(transport_component.get("covariates"))
    )
    if (
        not covariate_names
        or set(covariate_names) != set(source_rows)
        or set(covariate_names) != set(target_rows)
    ):
        raise ValueError("cycle_substrate_transport_profile_denominator_mismatch")
    transport = TransportContextEvidence(
        status=str(transport_component.get("status") or ""),
        source_context_id=str(source_profile.get("country_code") or ""),
        target_context_id=str(target_profile.get("country_code") or ""),
        source_profile_content_hash=str(source_profile.get("profile_content_hash") or ""),
        target_profile_content_hash=str(target_profile.get("profile_content_hash") or ""),
        substrate_input_content_hash=substrate_input_hash,
        context_binding_hash=context_binding_hash,
        covariates=tuple(
            TransportCovariateObservation(
                canonical_var=name,
                source_value=float(source_rows[name]["mean_value"]),
                target_value=float(target_rows[name]["mean_value"]),
                source_row_content_hash=str(source_rows[name].get("row_content_hash") or ""),
                target_row_content_hash=str(target_rows[name].get("row_content_hash") or ""),
            )
            for name in covariate_names
        ),
    )
    return build_cycle_substrate_context(
        design_problem_ref=design_problem_ref,
        domain=domain,
        substrate_registry=registry,
        selected_registry_entry_hashes=selected_hashes,
        world_model_record=world_model_record,
        intervention_substrate=intervention_substrate,
        candidate_levers=tuple(candidates),
        transport_context=transport,
        source_pack_content_hash=historical_pack_hash,
        substrate_input_content_hash=substrate_input_hash,
    )


def second_domain_pack_supports_design_problem(
    bundle: Mapping[str, Any],
    design_problem: DesignProblem,
) -> bool:
    """Return whether verified pack evidence contains the requested outcome.

    Domain labels are intentionally excluded. The pack can support a problem
    only when its owner-derived outcome denominator names the exact requested
    variable; lever and transport evidence remain candidate-only downstream.
    """

    pack = _mapping(bundle.get("pack"))
    outcome_rows = _list_of_mappings(
        _mapping(_mapping(pack.get("components")).get("outcomes")).get("entries")
    )
    owner_outcomes = {
        str(row.get("canonical_var") or "").strip()
        for row in outcome_rows
        if str(row.get("canonical_var") or "").strip()
    }
    return design_problem.outcome_of_interest.target_variable in owner_outcomes


def _build_cycle_substrate_input_projection(
    census: Mapping[str, Any],
    facts: Mapping[str, Any],
) -> dict[str, Any]:
    """Assemble the stable owner projection before any cycle or gap runs."""

    chosen = str(facts["chosen_candidate"])
    l1_detail_query = _mapping(facts.get("l1_detail_query"))
    detail_rows = _mapping(facts.get("l1_details"))
    outcome_entries = [
        _pack_l1_entry(
            detail_rows[str(row["canonical_var"])],
            "outcome",
            l1_detail_query,
        )
        for row in _list_of_mappings(facts.get("outcome_rows"))
    ]
    covariate_entries = [
        _pack_l1_entry(
            detail_rows[str(row["canonical_var"])],
            "transport_covariate",
            l1_detail_query,
        )
        for row in _list_of_mappings(facts.get("covariate_rows"))
    ]
    l2_component = _mapping(_mapping(census["candidates"])[chosen].get("l2_scholar_kg"))
    selected_registry_hashes = _list_of_strings(
        _mapping(facts.get("s0_registry")).get("selected_l2_query_entry_hashes")
    )
    if len(selected_registry_hashes) != 1:
        raise OwnerDataUnavailableError(
            "cycle substrate intake requires exactly one selected L2 registry entry"
        )
    lever_entries = [
        _pack_l2_lever_entry(
            row,
            l2_component,
            selected_registry_entry_hash=selected_registry_hashes[0],
        )
        for row in _list_of_mappings(facts.get("l2_levers"))
    ]
    attempts = _list_of_mappings(_mapping(facts.get("l6_owner")).get("writability_attempts"))
    writable = [item for item in attempts if item.get("status") == "owner_writable"]
    payload = {
        "selected_domain": chosen,
        "components": {
            "outcomes": {
                "owner": "L1 DCAT ds_observations",
                "selection_rule": (
                    "two highest-observation specific panel outcomes plus one "
                    "highest-observation non-panel outcome"
                ),
                "entries": outcome_entries,
            },
            "lever_vocabulary": {
                "owner": "L2 scholar knowledge graph ac_causal_claims",
                "selection_rule": ("top owner causal cause/effect groups ranked by claim count"),
                "entries": lever_entries,
                "s0_registration_status": "bridge_missing_no_new_registry_format",
                "gap_ref": "s0_to_l6_world_slot_bridge_missing",
            },
            "owner_writability": {
                "owner": "L6 intervention substrate resolver",
                "s0_registry_content_hash": _mapping(facts.get("s0_registry")).get("content_hash"),
                "s0_education_entries": _mapping(facts.get("s0_registry")).get(
                    "education_relevant_entries"
                ),
                "l6_bundle_content_hash": _mapping(facts.get("l6_owner")).get(
                    "bundle_content_hash"
                ),
                "attempts": attempts,
                "positive_writable_count": len(writable),
                "status": "thin_or_zero_is_honest",
            },
            "substrate_registry": {
                "owner": _SUBSTRATE_REGISTRY_OWNER,
                "content_hash": _mapping(facts.get("s0_registry")).get("content_hash"),
                "substrate_version_id": _mapping(facts.get("s0_registry")).get(
                    "substrate_version_id"
                ),
                "selected_entry_hashes": selected_registry_hashes,
                "registry_owner_query_ref": "owner_query_results.s0_registry",
                "selection_evidence": {
                    **_mapping(_mapping(facts.get("s0_registry")).get("selection_evidence")),
                    "owner_query_ref": "owner_query_results.l2_selected_levers",
                    "owner_query_source_ref": l2_component.get("owner_query_source_ref"),
                    "query_id": l2_component.get("query_id"),
                    "query_content_hash": l2_component.get("query_content_hash"),
                    "query_response_content_hash": l2_component.get("response_content_hash"),
                },
                "authority_purpose": "candidate_evidence_intake_only",
            },
            "transport_context": {
                "owner": "L1 DCAT plus L2 exact concept presence",
                "covariates": covariate_entries,
                "source_context": facts["source_context"],
                "target_context": facts["target_context"],
                "status": "candidate_context_only_not_transport_authority",
            },
            "grounding_reference_coverage": {
                "owner": "L2 scholar knowledge graph",
                "coverage": {
                    key: l2_component[key]
                    for key in (
                        "variable_count",
                        "causal_claim_count",
                        "parameter_estimate_count",
                        "edge_count",
                        "transport_score_count",
                    )
                },
                "owner_query": {
                    "query_id": l2_component["query_id"],
                    "query_content_hash": l2_component["query_content_hash"],
                    "response_content_hash": l2_component["response_content_hash"],
                },
            },
        },
        "owner_query_results": {
            "s0_registry": {
                "owner": _SUBSTRATE_REGISTRY_OWNER,
                "content_hash": _mapping(facts.get("s0_registry")).get("content_hash"),
                "substrate_version_id": _mapping(facts.get("s0_registry")).get(
                    "substrate_version_id"
                ),
                "registry_payload": _mapping(facts.get("s0_registry")).get("registry_payload"),
            },
            "l1_selected_entry_details": l1_detail_query,
            "l2_selected_levers": {
                "query_id": l2_component["query_id"],
                "query_content_hash": l2_component["query_content_hash"],
                "response_content_hash": l2_component["response_content_hash"],
                "owner_query_source_ref": l2_component["owner_query_source_ref"],
                "rows": _list_of_mappings(facts.get("l2_levers")),
            },
            "l2_exact_domain_measure_names": facts["l2_exact_query"],
            "l1_selected_context_profiles": facts["l1_context_query"],
        },
    }
    payload["substrate_input_content_hash"] = second_domain_substrate_input_content_hash(payload)
    return payload


def _build_pack(
    root: Path,
    census: Mapping[str, Any],
    facts: Mapping[str, Any],
    smoke_problem: Mapping[str, Any],
    cycle_trace: Mapping[str, Any],
    gaps: Mapping[str, Any],
    substrate_input: Mapping[str, Any],
) -> dict[str, Any]:
    chosen = str(substrate_input["selected_domain"])
    expected_input_hash = second_domain_substrate_input_content_hash(substrate_input)
    if substrate_input.get("substrate_input_content_hash") != expected_input_hash:
        raise ValueError("cycle_substrate_input_projection_hash_mismatch")
    base_commit = N10A_BASE_COMMIT
    proof_head_commit = N10A_PROOF_HEAD_COMMIT
    changed_paths = _historical_task_changed_paths(
        root,
        base=base_commit,
        proof_head=proof_head_commit,
    )
    engine_paths = [path for path in changed_paths if path.startswith("src/polisyos/")]
    out_of_scope_paths = [path for path in changed_paths if not _task_scope_path_allowed(path)]
    n7_attempt = _mapping(facts.get("n7_attempt"))
    n7_runtime_metrics = _mapping(n7_attempt.get("runtime_metrics"))
    n7_content = {key: value for key, value in n7_attempt.items() if key != "runtime_metrics"}
    payload = {
        "schema_version": SCHEMA_VERSION,
        "artifact_kind": "policy_design_case.gy_n10a.second_domain_pack",
        "rule_version": RULE_VERSION,
        "producer": PRODUCER,
        "selected_domain": chosen,
        "content_addressing": {
            "cache_semantics": "E1 content-addressed frozen manifest",
            "journal_semantics": "E6 gaps are explicit because existing N7 has no durable L2/L3 journal artifact",
            "live_attempt_semantics": (
                "E8 one journal-first N4 owner capture, then content-addressed replay"
            ),
        },
        "census_content_hash": census["census_content_hash"],
        "smoke_problem_content_hash": smoke_problem["smoke_problem_content_hash"],
        "cycle_trace_content_hash": cycle_trace["trace_content_hash"],
        "gap_report_content_hash": gaps["gap_report_content_hash"],
        "content_hash_excluded_fields": ["runtime_metrics"],
        "components": copy.deepcopy(substrate_input["components"]),
        "owner_query_results": copy.deepcopy(substrate_input["owner_query_results"]),
        "distinctness": {
            "first_vertical_comparator": _first_vertical_comparator(root),
            "selected_method_family": "non_panel_short_series",
            "computed_status": "must_pass_validator",
        },
        "n7_acquisition": {
            **n7_content,
            "gap_refs": [
                "owner_registration_derivation_missing",
                "journal_raw_evidence_persistence_missing",
                "s0_to_l6_world_slot_bridge_missing",
            ],
        },
        "runtime_metrics": {"n7_acquisition": n7_runtime_metrics},
        "zero_engine_code": {
            "scope_semantics": "historical_commit_range",
            "task_base_commit": base_commit,
            "proof_head_commit": proof_head_commit,
            "changed_paths": changed_paths,
            "changed_engine_paths": engine_paths,
            "out_of_scope_paths": out_of_scope_paths,
            "status": "pass" if not engine_paths and not out_of_scope_paths else "fail",
        },
        "capability_reality": {
            "state": "stage_1_bridges_closed_with_typed_n7_infra_residuals",
            "surface": "pack_manifest_and_gap_report",
            "surface_out_of_scope": False,
        },
    }
    content_addressing = _mapping(payload.get("content_addressing"))
    content_addressing["historical_source_pack_content_hash"] = _historical_n10a_pack_content_hash(
        root
    )
    content_addressing["substrate_input_content_hash"] = expected_input_hash
    payload["content_addressing"] = content_addressing
    return _with_content_hash(
        payload,
        "manifest_content_hash",
        excluded_fields=("runtime_metrics",),
    )


def _pack_l1_entry(row: Mapping[str, Any], role: str, query: Mapping[str, Any]) -> dict[str, Any]:
    payload = {
        "canonical_var": str(row["canonical_var"]),
        "role": role,
        "datasets": int(row["datasets"]),
        "dataset_ids": list(row["dataset_ids"]),
        "observations": int(row["observations"]),
        "geographic_units": int(row["geographic_units"]),
        "periods": int(row["periods"]),
        "min_period": row["min_period"],
        "max_period": row["max_period"],
        "owner_evidence": {
            "owner": "L1 DCAT ds_observations",
            "query_id": query["query_id"],
            "query_content_hash": query["query_content_hash"],
            "query_response_content_hash": query["response_content_hash"],
            "source_row_content_hash": row["row_content_hash"],
        },
    }
    return _with_content_hash(payload, "entry_content_hash")


def _pack_l2_lever_entry(
    row: Mapping[str, Any],
    query: Mapping[str, Any],
    *,
    selected_registry_entry_hash: str,
) -> dict[str, Any]:
    """Project one L2 causal owner row into its exact candidate lever entry."""

    payload = {
        "lever_id": _identifier(str(row["cause"])),
        "instrument": str(row["cause"]),
        "target_concept": str(row["effect"]),
        "status": "candidate_unbound",
        "selected_registry_entry_hash": selected_registry_entry_hash,
        "owner_evidence": {
            "owner": "L2 scholar knowledge graph ac_causal_claims",
            "query_id": query["query_id"],
            "query_content_hash": query["query_content_hash"],
            "query_response_content_hash": query["response_content_hash"],
            "source_row_content_hash": row["row_content_hash"],
            "claim_ids": row["claim_ids"],
        },
    }
    return _with_content_hash(payload, "entry_content_hash")


def _validate_artifact_hash(
    payload: Mapping[str, Any],
    field: str,
    issues: list[dict[str, Any]],
) -> None:
    if not payload:
        issues.append({"code": "artifact_payload_missing", "field": field})
        return
    declared_exclusions = frozenset(_list_of_strings(payload.get("content_hash_excluded_fields")))
    allowed_exclusions = _CONTENT_HASH_ALLOWED_EXCLUSIONS.get(field, frozenset())
    if declared_exclusions != allowed_exclusions:
        issues.append(
            {
                "code": "artifact_content_hash_exclusion_invalid",
                "field": field,
                "declared": sorted(declared_exclusions),
                "allowed": sorted(allowed_exclusions),
            }
        )
    expected = _hash(
        {
            key: value
            for key, value in payload.items()
            if key != field and key not in allowed_exclusions
        }
    )
    if payload.get(field) != expected:
        issues.append({"code": "artifact_content_hash_drift", "field": field})


def _validate_census_selection(census: Mapping[str, Any], issues: list[dict[str, Any]]) -> None:
    candidates = _mapping(census.get("candidates"))
    reconstructed = _rank_candidates(
        {str(key): _mapping(value) for key, value in candidates.items()}
    )
    decision = _mapping(census.get("decision"))
    if decision.get("ranking") != reconstructed:
        issues.append({"code": "census_ranking_not_recomputable"})
    eligible = [row for row in reconstructed if bool(row.get("eligible"))]
    expected_choice = (
        str((eligible or reconstructed)[0].get("candidate_id", "")) if reconstructed else ""
    )
    if decision.get("chosen_candidate") != expected_choice:
        issues.append({"code": "census_decision_not_measured_ranking"})
    if bool(decision.get("all_candidates_ineligible")) != (not bool(eligible)):
        issues.append({"code": "census_all_ineligible_status_drift"})
    timings = _mapping(_mapping(census.get("runtime_metrics")).get("query_timings_seconds"))
    if set(timings) != {
        "l1_candidate_aggregate",
        "l2_candidate_aggregate",
        "l2_candidate_exact_measure_names",
    } or any(
        not isinstance(value, (float, int)) or float(value) < 0.0 for value in timings.values()
    ):
        issues.append({"code": "census_query_timings_missing_or_invalid"})


def _validate_owner_derived_entries(
    census: Mapping[str, Any],
    pack: Mapping[str, Any],
    issues: list[dict[str, Any]],
) -> None:
    chosen = str(pack.get("selected_domain") or "")
    candidate = _mapping(_mapping(census.get("candidates")).get(chosen))
    l1_census_rows = {
        str(row.get("canonical_var")): row
        for row in _list_of_mappings(_mapping(candidate.get("l1_dcat")).get("rows"))
    }
    components = _mapping(pack.get("components"))
    owner_queries = _mapping(pack.get("owner_query_results"))
    l1_details = _mapping(owner_queries.get("l1_selected_entry_details"))
    detail_rows = {
        str(row.get("canonical_var")): row for row in _list_of_mappings(l1_details.get("rows"))
    }
    for component_name, field, expected_role in (
        ("outcomes", "entries", "outcome"),
        ("transport_context", "covariates", "transport_covariate"),
    ):
        entries = _list_of_mappings(_mapping(components.get(component_name)).get(field))
        for entry in entries:
            evidence = entry.get("owner_evidence")
            canonical_var = str(entry.get("canonical_var") or "")
            detail = detail_rows.get(canonical_var)
            census_row = l1_census_rows.get(canonical_var)
            if not isinstance(evidence, Mapping) or detail is None or census_row is None:
                issues.append({"code": "pack_entry_not_owner_derived", "entry": canonical_var})
                continue
            if evidence.get("source_row_content_hash") != detail.get("row_content_hash"):
                issues.append({"code": "pack_entry_owner_evidence_drift", "entry": canonical_var})
            if int(entry.get("observations", -1)) != int(detail.get("observations", -2)):
                issues.append({"code": "pack_entry_l1_count_drift", "entry": canonical_var})
            if int(detail.get("observations", -1)) != int(census_row.get("observations", -2)):
                issues.append({"code": "pack_entry_census_count_drift", "entry": canonical_var})
            expected = _pack_l1_entry(detail, expected_role, l1_details)
            if entry != expected:
                issues.append({"code": "pack_entry_owner_projection_drift", "entry": canonical_var})
    l2_query = _mapping(owner_queries.get("l2_selected_levers"))
    selected_registry_hashes = _list_of_strings(
        _mapping(components.get("substrate_registry")).get("selected_entry_hashes")
    )
    if len(selected_registry_hashes) != 1:
        issues.append({"code": "cycle_substrate_registry_selection_denominator_invalid"})
    lever_rows = {
        (str(row.get("cause")), str(row.get("effect"))): row
        for row in _list_of_mappings(l2_query.get("rows"))
    }
    for entry in _list_of_mappings(_mapping(components.get("lever_vocabulary")).get("entries")):
        evidence = entry.get("owner_evidence")
        key = (str(entry.get("instrument")), str(entry.get("target_concept")))
        source = lever_rows.get(key)
        if not isinstance(evidence, Mapping) or source is None:
            issues.append({"code": "pack_entry_not_owner_derived", "entry": key[0]})
            continue
        if evidence.get("source_row_content_hash") != source.get("row_content_hash"):
            issues.append({"code": "pack_entry_owner_evidence_drift", "entry": key[0]})
        if len(selected_registry_hashes) != 1:
            continue
        expected = _pack_l2_lever_entry(
            source,
            l2_query,
            selected_registry_entry_hash=selected_registry_hashes[0],
        )
        if entry != expected:
            issues.append({"code": "pack_entry_owner_projection_drift", "entry": key[0]})
    grounding = _mapping(components.get("grounding_reference_coverage"))
    expected_coverage = {
        key: _mapping(candidate.get("l2_scholar_kg")).get(key)
        for key in (
            "variable_count",
            "causal_claim_count",
            "parameter_estimate_count",
            "edge_count",
            "transport_score_count",
        )
    }
    if grounding.get("coverage") != expected_coverage:
        issues.append({"code": "grounding_coverage_owner_projection_drift"})
    expected_grounding_query = {
        "query_id": candidate.get("l2_scholar_kg", {}).get("query_id"),
        "query_content_hash": candidate.get("l2_scholar_kg", {}).get("query_content_hash"),
        "response_content_hash": candidate.get("l2_scholar_kg", {}).get("response_content_hash"),
    }
    if grounding.get("owner_query") != expected_grounding_query:
        issues.append({"code": "grounding_coverage_owner_evidence_drift"})
    transport = _mapping(components.get("transport_context"))
    profile_query = _mapping(owner_queries.get("l1_selected_context_profiles"))
    try:
        expected_source, expected_target = _select_context_pair(
            _list_of_mappings(profile_query.get("rows"))
        )
    except OwnerDataUnavailableError:
        issues.append({"code": "transport_context_owner_data_missing"})
    else:
        if (
            transport.get("source_context") != expected_source
            or transport.get("target_context") != expected_target
        ):
            issues.append({"code": "transport_context_owner_projection_drift"})
    lever_entries = _list_of_mappings(_mapping(components.get("lever_vocabulary")).get("entries"))
    writability_attempts = _list_of_mappings(
        _mapping(components.get("owner_writability")).get("attempts")
    )
    if {str(item.get("instrument")) for item in lever_entries} != {
        str(item.get("instrument")) for item in writability_attempts
    }:
        issues.append({"code": "owner_writability_denominator_mismatch"})


def _validate_cycle_substrate_registry(
    root: Path,
    census: Mapping[str, Any],
    pack: Mapping[str, Any],
    issues: list[dict[str, Any]],
    *,
    rederive_current_owner: bool = True,
    source_context: CandidateSubstrateSourceContext | None = None,
) -> None:
    """Resolve and content-bind the registry evidence used by cycle intake."""

    addressing = _mapping(pack.get("content_addressing"))
    try:
        historical_hash = _historical_n10a_pack_content_hash(root)
    except RuntimeError as exc:
        issues.append({"code": "historical_source_pack_unresolvable", "error": str(exc)})
    else:
        if addressing.get("historical_source_pack_content_hash") != historical_hash:
            issues.append({"code": "historical_source_pack_content_hash_mismatch"})
    if addressing.get("substrate_input_content_hash") != second_domain_substrate_input_content_hash(
        pack
    ):
        issues.append({"code": "cycle_substrate_input_content_hash_mismatch"})

    components = _mapping(pack.get("components"))
    component = _mapping(components.get("substrate_registry"))
    owner_queries = _mapping(pack.get("owner_query_results"))
    owner_registry = _mapping(owner_queries.get("s0_registry"))
    registry_payload = _mapping(owner_registry.get("registry_payload"))
    if not component or not owner_registry or not registry_payload:
        issues.append({"code": "cycle_substrate_registry_payload_missing"})
        return
    try:
        registry = SubstrateRegistry.model_validate(registry_payload)
    except ValueError as exc:
        issues.append(
            {
                "code": "cycle_substrate_registry_payload_invalid",
                "error": str(exc),
            }
        )
        return
    if (
        component.get("owner") != _SUBSTRATE_REGISTRY_OWNER
        or owner_registry.get("owner") != _SUBSTRATE_REGISTRY_OWNER
        or registry.producer_ref != _SUBSTRATE_REGISTRY_PRODUCER
    ):
        issues.append({"code": "cycle_substrate_registry_producer_mismatch"})
    query_owner_registry = registry
    if rederive_current_owner:
        if source_context is None:
            live_registry = _cached_owner_substrate_registry(root.resolve().as_posix())
        else:
            source_root = source_context.require_source_owner_root(root)
            live_registry = build_substrate_registry_from_existing_catalogs(
                root,
                source_owner_root=source_root,
            )
        if registry.model_dump(mode="json") != live_registry.model_dump(mode="json"):
            issues.append({"code": "cycle_substrate_registry_owner_rederive_mismatch"})
        query_owner_registry = live_registry

    expected_version_id = "substrate_version_" + registry.content_hash.removeprefix("sha256:")[:16]
    if registry.substrate_version_id != expected_version_id:
        issues.append({"code": "cycle_substrate_registry_version_id_mismatch"})
    if (
        owner_registry.get("content_hash") != registry.content_hash
        or component.get("content_hash") != registry.content_hash
        or _mapping(components.get("owner_writability")).get("s0_registry_content_hash")
        != registry.content_hash
    ):
        issues.append({"code": "cycle_substrate_registry_content_hash_mismatch"})
    if (
        owner_registry.get("substrate_version_id") != registry.substrate_version_id
        or component.get("substrate_version_id") != registry.substrate_version_id
    ):
        issues.append({"code": "cycle_substrate_registry_version_projection_mismatch"})
    if component.get("registry_owner_query_ref") != "owner_query_results.s0_registry":
        issues.append({"code": "cycle_substrate_registry_owner_ref_mismatch"})
    if component.get("authority_purpose") != "candidate_evidence_intake_only":
        issues.append({"code": "cycle_substrate_registry_authority_boundary_missing"})

    selected_hashes = _list_of_strings(component.get("selected_entry_hashes"))
    if len(selected_hashes) != 1 or len(selected_hashes) != len(set(selected_hashes)):
        issues.append({"code": "cycle_substrate_registry_selection_denominator_invalid"})
        return
    entries_by_hash = {entry.entry_content_hash: entry for entry in registry.entries}
    selected_entry = entries_by_hash.get(selected_hashes[0])
    if selected_entry is None:
        issues.append({"code": "cycle_substrate_registry_selected_entry_unresolved"})
        return
    if selected_entry.layer.value != "L2":
        issues.append({"code": "cycle_substrate_registry_selected_entry_not_l2"})
    selection = _mapping(component.get("selection_evidence"))
    query = _mapping(owner_queries.get("l2_selected_levers"))
    chosen = str(pack.get("selected_domain") or "")
    try:
        installed_query = installed_universality_history(
            root, N10A_PROOF_HEAD_COMMIT, CENSUS_OUTPUT
        )
        historical_query = (
            _historical_n10a_l2_query_evidence(root.resolve().as_posix())
            if installed_query is None
            else _parse_historical_n10a_l2_query_evidence(installed_query)
        )
        canonical_source_ref = "repo://" + _repo_relative_mounted_evidence_path(
            root / DEFAULT_L2_SCHOLAR_KG_PATH,
            root,
        )
    except (RuntimeError, SourceHashCheckoutPathError) as exc:
        issues.append(
            {
                "code": "cycle_substrate_registry_historical_query_unresolvable",
                "error": str(exc),
            }
        )
        return
    try:
        current_query = _verified_l2_query_evidence(
            census,
            context="current",
        )
    except RuntimeError as exc:
        issues.append(
            {
                "code": "cycle_substrate_registry_query_census_mismatch",
                "error": str(exc),
            }
        )
        return
    if historical_query.owner_query_source_ref != canonical_source_ref:
        issues.append({"code": "cycle_substrate_registry_historical_source_mismatch"})
        return
    canonical_query = {
        "query_id": historical_query.query_id,
        "query_content_hash": historical_query.query_content_hash,
        "response_content_hash": historical_query.response_content_hash,
        "owner_query_source_ref": canonical_source_ref,
    }
    if (
        chosen != historical_query.candidate_id
        or current_query != historical_query
        or any(query.get(key) != value for key, value in canonical_query.items())
    ):
        issues.append({"code": "cycle_substrate_registry_query_census_mismatch"})

    owner_query_entries = [
        entry
        for entry in query_owner_registry.entries
        if entry.layer.value == "L2"
        and any(
            ref.split("#", 1)[0] == canonical_source_ref
            for ref in (*entry.provenance_refs, *entry.authority_refs)
        )
    ]
    if len(owner_query_entries) != 1:
        issues.append(
            {
                "code": "cycle_substrate_registry_query_owner_denominator_invalid",
                "resolved_entry_count": len(owner_query_entries),
            }
        )
    elif selected_hashes[0] != owner_query_entries[0].entry_content_hash:
        issues.append({"code": "cycle_substrate_registry_selected_entry_not_query_owner"})
    expected_query_evidence = {
        "owner_query_ref": "owner_query_results.l2_selected_levers",
        "owner_query_source_ref": canonical_query["owner_query_source_ref"],
        "query_id": canonical_query["query_id"],
        "query_content_hash": canonical_query["query_content_hash"],
        "query_response_content_hash": canonical_query["response_content_hash"],
    }
    if any(selection.get(key) != value for key, value in expected_query_evidence.items()):
        issues.append({"code": "cycle_substrate_registry_selection_evidence_mismatch"})
    source_ref = str(selection.get("owner_query_source_ref") or "")
    source_matches = [
        ref
        for ref in (*selected_entry.provenance_refs, *selected_entry.authority_refs)
        if ref.split("#", 1)[0] == source_ref
    ]
    if not source_ref.startswith("repo://") or not source_matches:
        issues.append({"code": "cycle_substrate_registry_selection_evidence_mismatch"})

    lever_entries = _list_of_mappings(_mapping(components.get("lever_vocabulary")).get("entries"))
    if not lever_entries or {
        str(entry.get("selected_registry_entry_hash")) for entry in lever_entries
    } != set(selected_hashes):
        issues.append({"code": "cycle_substrate_lever_registry_binding_mismatch"})


def _verified_legacy_pack_manifest(pack: Mapping[str, Any]) -> bool:
    """Match the pinned pre-binding pack after checking its content digest."""

    if pack.get("manifest_content_hash") not in _LEGACY_UNBOUND_N7_PACK_MANIFEST_HASHES:
        return False
    issues: list[dict[str, Any]] = []
    _validate_artifact_hash(pack, "manifest_content_hash", issues)
    return not issues


def _validate_n7_attempt(
    root: Path,
    pack: Mapping[str, Any],
    issues: list[dict[str, Any]],
) -> None:
    """Require one real, journal-first N7 attempt without granting it pack authority."""

    attempt = _mapping(pack.get("n7_acquisition"))
    if int(attempt.get("receipt_count", 0)) != 1 or not attempt.get(
        "one_live_variable_per_attempt"
    ):
        issues.append({"code": "n7_live_attempt_denominator_invalid"})
        return
    current_input_hash: str | None = None
    try:
        expected_input_hash = _n7_attempt_input_content_hash_from_pack(pack)
    except ValueError as exc:
        issues.append({"code": str(exc)})
    else:
        current_input_hash = expected_input_hash
        if attempt.get("attempt_input_content_hash") != expected_input_hash:
            issues.append({"code": "n7_attempt_input_content_hash_mismatch"})
    runtime_metrics = _mapping(pack.get("runtime_metrics"))
    operational = _mapping(runtime_metrics.get("n7_acquisition"))
    receipt_content = _mapping(attempt.get("receipt_content"))
    receipt_bound_input_hash = _mapping(receipt_content.get("acquisition_request")).get(
        "attempt_input_content_hash"
    )
    legacy_unbound_receipt = receipt_bound_input_hash is None
    if legacy_unbound_receipt:
        if pack.get("manifest_content_hash") not in _LEGACY_UNBOUND_N7_PACK_MANIFEST_HASHES:
            issues.append({"code": "n7_receipt_input_binding_missing"})
    elif receipt_bound_input_hash != current_input_hash:
        issues.append({"code": "n7_receipt_input_binding_mismatch"})
    exact_historical_no_result = False
    try:
        historical_pack = _historical_n10a_pack_payload(root)
    except RuntimeError as exc:
        issues.append({"code": "n7_historical_receipt_unresolvable", "error": str(exc)})
    else:
        historical_attempt = _mapping(historical_pack.get("n7_acquisition"))
        historical_receipt_content = _mapping(historical_attempt.get("receipt_content"))
        historical_bound_input_hash = _mapping(
            historical_receipt_content.get("acquisition_request")
        ).get("attempt_input_content_hash")
        exact_historical_receipt = (
            attempt.get("receipt_content_hash") == historical_attempt.get("receipt_content_hash")
            and receipt_content == historical_receipt_content
            and attempt.get("raw_response_hash_checks")
            == historical_attempt.get("raw_response_hash_checks")
        )
        historical_bytes_required = legacy_unbound_receipt or (
            current_input_hash is not None and historical_bound_input_hash == current_input_hash
        )
        if historical_bytes_required and not exact_historical_receipt:
            issues.append({"code": "n7_historical_receipt_mismatch"})
        exact_historical_no_result = (
            legacy_unbound_receipt
            and exact_historical_receipt
            and current_input_hash is not None
            and attempt.get("attempt_input_content_hash") == current_input_hash
            and _verified_legacy_pack_manifest(pack)
        )
    _validate_n7_receipt_evidence(
        attempt, operational, issues, exact_historical_no_result=exact_historical_no_result
    )


def _validate_n7_receipt_evidence(
    attempt: Mapping[str, Any],
    operational: Mapping[str, Any],
    issues: list[dict[str, Any]],
    *,
    exact_historical_no_result: bool = False,
) -> None:
    """Verify one journal-first N7 receipt and retain strict currentness findings."""

    issue_count = len(issues)
    receipt_content = _mapping(attempt.get("receipt_content"))
    time_paths = _n7_content_time_paths(receipt_content)
    if "receipt" in attempt or time_paths:
        issues.append({"code": "capture_time_content_bound", "paths": time_paths})
    if "receipt" in operational:
        issues.append({"code": "n7_operational_receipt_duplicate"})
    try:
        reconstructed_payload = _reconstruct_n7_receipt_payload(receipt_content, operational)
        receipt = AcquisitionReceipt.model_validate(reconstructed_payload)
    except ValueError as exc:
        code = (
            "n7_operational_capture_metadata_missing"
            if "n7_operational_capture_metadata_missing" in str(exc)
            else "n7_receipt_invalid"
        )
        issues.append({"code": code, "error": str(exc)})
        return
    expected_content = _n7_owner_evidence_projection(reconstructed_payload)
    if receipt_content != expected_content:
        issues.append({"code": "n7_receipt_content_projection_drift"})
    if attempt.get("receipt_content_hash") != _hash(expected_content):
        issues.append({"code": "n7_receipt_content_hash_drift"})
    expected_operational = _n7_operational_metadata(reconstructed_payload)
    if (
        operational.get("receipt_generated_at") != expected_operational.get("receipt_generated_at")
        or operational.get("planner_report_generated_at")
        != expected_operational.get("planner_report_generated_at")
        or operational.get("owner_capture_times") != expected_operational.get("owner_capture_times")
    ):
        issues.append({"code": "n7_operational_capture_metadata_drift"})
    receipt_issues = list(validate_acquisition_receipt(receipt))
    artifacts = _list_of_mappings(reconstructed_payload.get("owner_artifacts"))
    journals = _list_of_mappings(reconstructed_payload.get("journal_entries"))
    if receipt.compiled_spec_count != 1 or len(artifacts) != 1 or len(journals) != 1:
        issues.append({"code": "n7_live_attempt_denominator_invalid"})
    if any(item.get("status") != "journaled" for item in journals):
        issues.append({"code": "n7_journal_not_first"})
    raw_checks: list[dict[str, Any]] = []
    for artifact in artifacts:
        payload = _mapping(artifact.get("payload"))
        response = _mapping(payload.get("owner_response"))
        actual = payload.get("raw_owner_response_hash")
        expected = _n7_owner_response_hash(response)
        raw_checks.append(
            {
                "artifact_ref": artifact.get("artifact_ref"),
                "raw_response_hash": actual,
                "recomputed_raw_response_hash": expected,
                "matches": actual == expected,
            }
        )
        if artifact.get("owner_component") != "fabric.retrieval":
            issues.append({"code": "n7_owner_not_real_fabric_gateway"})
    if any(not row["matches"] for row in raw_checks):
        issues.append({"code": "n7_raw_response_hash_drift"})
    if attempt.get("raw_response_hash_checks") != raw_checks:
        issues.append({"code": "n7_recorded_raw_response_check_drift"})
    if attempt.get("owner_rederive_status") != "pass":
        issues.append({"code": "n7_owner_rederive_failed"})
    if attempt.get("pack_entry_rejection_reason") != _n7_pack_entry_rejection_reason(artifacts):
        issues.append({"code": "n7_registration_rejection_reason_drift"})
    if attempt.get("pack_entry_eligible") is not False or not attempt.get(
        "pack_entry_rejection_reason"
    ):
        issues.append({"code": "n7_registration_authority_boundary_leak"})
    if receipt_issues:
        issue: dict[str, Any] = {
            "code": "n7_receipt_owner_validation_failed",
            "issues": receipt_issues,
        }
        if (
            exact_historical_no_result
            and len(issues) == issue_count
            and receipt_issues
            == [{"code": "acquisition_receipt_current_context_replay_unavailable"}]
            and receipt.status == "completed_no_results"
            and receipt.no_result_costed_gap
            and receipt.real_grounding_result_count == 0
            and receipt.network_call_count == 0
            and receipt.grown_world_after_ref == receipt.grown_world_before_ref
            and not receipt.grown_world_added_slots
        ):
            issue["historical_replay"] = {
                "status": "pass",
                "predicate": "independently_reconciled",
                "proof_head_commit": N10A_PROOF_HEAD_COMMIT,
                "receipt_content_hash": attempt["receipt_content_hash"],
            }
        issues.append(issue)


def _validate_distinctness(
    root: Path, pack: Mapping[str, Any], issues: list[dict[str, Any]]
) -> None:
    comparator = _first_vertical_comparator(root)
    components = _mapping(pack.get("components"))
    outcomes = {
        str(entry.get("canonical_var"))
        for entry in _list_of_mappings(_mapping(components.get("outcomes")).get("entries"))
    }
    covariates = {
        str(entry.get("canonical_var"))
        for entry in _list_of_mappings(
            _mapping(components.get("transport_context")).get("covariates")
        )
    }
    levers = {
        str(entry.get("instrument"))
        for entry in _list_of_mappings(_mapping(components.get("lever_vocabulary")).get("entries"))
    }
    if outcomes.intersection(set(comparator["outcome_canonical_vars"])):
        issues.append({"code": "distinctness_outcome_overlap"})
    transport_comparison_status = comparator.get("transport_comparison_status")
    if (
        transport_comparison_status == "evaluated_measured_first_vertical_context"
        and covariates.intersection(set(comparator["transport_covariates"]))
    ):
        issues.append({"code": "distinctness_covariate_overlap"})
    if transport_comparison_status not in {
        "evaluated_measured_first_vertical_context",
        "not_evaluated_first_vertical_context_unresolved",
    }:
        issues.append({"code": "distinctness_transport_comparison_status_invalid"})
    if levers.intersection(set(comparator["lever_vocabulary"])):
        issues.append({"code": "distinctness_lever_overlap"})
    if pack.get("distinctness", {}).get("selected_method_family") == comparator["method_family"]:
        issues.append({"code": "distinctness_method_family_overlap"})
    if not covariates:
        issues.append({"code": "transport_covariate_denominator_empty"})


def _validate_coverage_denominators(
    census: Mapping[str, Any],
    pack: Mapping[str, Any],
    gaps: Mapping[str, Any],
    issues: list[dict[str, Any]],
) -> None:
    candidates = _mapping(census.get("candidates"))
    for candidate_id, candidate_value in candidates.items():
        candidate = _mapping(candidate_value)
        configured = _list_of_strings(
            _mapping(candidate.get("selection_input")).get("l1_canonical_vars")
        )
        l1 = _mapping(candidate.get("l1_dcat"))
        observed = _list_of_mappings(l1.get("rows"))
        missing = _list_of_strings(l1.get("missing_canonical_vars"))
        if len(configured) != len(observed) + len(missing):
            issues.append({"code": "coverage_denominator_not_full", "candidate": candidate_id})
        l2 = _mapping(candidate.get("l2_scholar_kg"))
        feasibility = _mapping(candidate.get("lever_feasibility"))
        transport = _mapping(candidate.get("transport_feasibility"))
        ranking = next(
            (
                row
                for row in _list_of_mappings(_mapping(census.get("decision")).get("ranking"))
                if row.get("candidate_id") == candidate_id
            ),
            {},
        )
        ineligible_reasons = set(_list_of_strings(_mapping(ranking).get("ineligible_reasons")))
        top_levers = _list_of_mappings(l2.get("top_levers"))
        if int(l2.get("lever_cause_count", 0)) == 0 and (
            "owner_derived_lever_vocabulary_empty" not in ineligible_reasons
        ):
            issues.append(
                {"code": "lever_coverage_gap_silently_omitted", "candidate": candidate_id}
            )
        if len(_list_of_mappings(feasibility.get("l6_writability_attempts"))) != len(top_levers):
            issues.append(
                {"code": "lever_writability_denominator_not_full", "candidate": candidate_id}
            )
        if int(transport.get("jointly_measured_transport_count", 0)) == 0 and (
            "domain_transport_covariate_not_jointly_measured" not in ineligible_reasons
        ):
            issues.append(
                {"code": "transport_coverage_gap_silently_omitted", "candidate": candidate_id}
            )
    outcomes = _list_of_mappings(
        _mapping(_mapping(pack.get("components")).get("outcomes")).get("entries")
    )
    if not outcomes:
        issues.append({"code": "outcome_denominator_empty"})
    components = _mapping(pack.get("components"))
    lever_entries = _list_of_mappings(_mapping(components.get("lever_vocabulary")).get("entries"))
    if not lever_entries:
        issues.append({"code": "lever_coverage_denominator_empty"})
    writability_attempts = _list_of_mappings(
        _mapping(components.get("owner_writability")).get("attempts")
    )
    if not writability_attempts:
        issues.append({"code": "owner_writability_denominator_empty"})
    grounding_coverage = _mapping(
        _mapping(components.get("grounding_reference_coverage")).get("coverage")
    )
    if not grounding_coverage or any(
        not isinstance(value, int) or value < 0 for value in grounding_coverage.values()
    ):
        issues.append({"code": "grounding_coverage_denominator_invalid"})
    transport = _mapping(components.get("transport_context"))
    context_vars = {
        str(row.get("canonical_var"))
        for context_key in ("source_context", "target_context")
        for row in _list_of_mappings(_mapping(transport.get(context_key)).get("covariates"))
    }
    pack_covariates = {
        str(row.get("canonical_var")) for row in _list_of_mappings(transport.get("covariates"))
    }
    if not context_vars or not context_vars.issubset(pack_covariates):
        issues.append({"code": "transport_context_denominator_invalid"})
    if not _list_of_mappings(gaps.get("gaps")):
        issues.append({"code": "free_grow_gap_report_empty_without_proof"})


def _validate_gap_witnesses(
    root: Path,
    gaps: Mapping[str, Any],
    issues: list[dict[str, Any]],
) -> None:
    """Re-resolve every recorded seam and reject absent or checkout-bound witnesses."""

    records = {str(gap.get("gap_id")): gap for gap in _list_of_mappings(gaps.get("gaps"))}
    expected_ids = set(GAP_WITNESS_SPECS)
    if set(records) != expected_ids:
        issues.append(
            {
                "code": "gap_witness_coverage_drift",
                "expected_gap_ids": sorted(expected_ids),
                "recorded_gap_ids": sorted(records),
            }
        )
    for gap_id, expected_spec in GAP_WITNESS_SPECS.items():
        record = records.get(gap_id)
        if record is None:
            continue
        owner_evidence = _mapping(record.get("owner_evidence"))
        witness = _mapping(owner_evidence.get("seam_witness"))
        source_path = witness.get("source_path")
        symbol = witness.get("symbol")
        if not isinstance(source_path, str) or not isinstance(symbol, str) or not symbol:
            issues.append({"code": "gap_witness_target_missing", "gap_id": gap_id})
            continue
        if Path(source_path).is_absolute():
            issues.append(
                {
                    "code": "source_hash_checkout_path_dependent",
                    "gap_id": gap_id,
                    "source_path": source_path,
                }
            )
            continue
        observed_spec = GapWitnessSpec(source_path=source_path, symbol=symbol)
        try:
            actual = _resolve_gap_witness(root, observed_spec)
        except SourceHashCheckoutPathError as exc:
            issues.append(
                {
                    "code": "source_hash_checkout_path_dependent",
                    "gap_id": gap_id,
                    "error": str(exc),
                }
            )
            continue
        except (FileNotFoundError, SyntaxError, GapWitnessTargetMissingError) as exc:
            issues.append(
                {
                    "code": "gap_witness_target_missing",
                    "gap_id": gap_id,
                    "error": str(exc),
                }
            )
            continue
        if observed_spec != expected_spec:
            issues.append(
                {
                    "code": "gap_witness_catalog_drift",
                    "gap_id": gap_id,
                    "expected_source_path": expected_spec.source_path,
                    "expected_symbol": expected_spec.symbol,
                    "recorded_source_path": source_path,
                    "recorded_symbol": symbol,
                }
            )
        if witness != actual:
            issues.append({"code": "gap_witness_drift", "gap_id": gap_id})


def _validate_smoke_terminal(
    smoke_problem: Mapping[str, Any],
    cycle_trace: Mapping[str, Any],
    issues: list[dict[str, Any]],
    *,
    pack: Mapping[str, Any],
) -> None:
    """Validate the N6 trace with history and currentness assessed independently."""

    issue_count = len(issues)
    run_payload = _mapping(cycle_trace.get("generation_cycle_run"))
    try:
        run = GenerationCycleRun.model_validate(run_payload)
    except ValueError as exc:
        issues.append({"code": "smoke_generation_cycle_run_invalid", "error": str(exc)})
        return
    expected_problem_ref = _hash(_mapping(smoke_problem.get("design_problem")))
    if (
        cycle_trace.get("smoke_problem_content_hash")
        != smoke_problem.get("smoke_problem_content_hash")
        or run.design_problem_ref != expected_problem_ref
    ):
        issues.append({"code": "smoke_design_problem_ref_drift"})
    if any(cycle.design_problem_ref != expected_problem_ref for cycle in run.cycles):
        issues.append({"code": "smoke_design_problem_ref_drift"})
    cycles = list(run.cycles)
    terminal_values = {item.value for item in SearchTerminalKind}
    if cycle_trace.get("execution_status") != "completed" or not cycles:
        issues.append({"code": "smoke_terminal_not_honest"})
        return
    if any(cycle.terminal_kind not in terminal_values for cycle in cycles):
        issues.append({"code": "smoke_terminal_not_honest"})
    text = _canonical_json(cycle_trace).lower()
    forbidden = ("first_vertical_mismatch", "generation_port_missing", "traceback")
    if any(token in text for token in forbidden):
        issues.append({"code": "smoke_terminal_not_honest"})
    current_issues = list(validate_generation_cycle_run(run))
    archive_issues: list[dict[str, Any]] = []
    archive_bound = (
        run.schema_version == "policyos.runtime.generation_cycle_controller.v1"
        and pack.get("cycle_trace_content_hash") == cycle_trace.get("trace_content_hash")
        and pack.get("smoke_problem_content_hash")
        == smoke_problem.get("smoke_problem_content_hash")
        and _verified_legacy_pack_manifest(pack)
    )
    if archive_bound:
        _validate_artifact_hash(cycle_trace, "trace_content_hash", archive_issues)
        _validate_artifact_hash(smoke_problem, "smoke_problem_content_hash", archive_issues)
    replay_history = archive_bound and not archive_issues
    actual_n6_issues = (
        list(validate_generation_cycle_run_history(run_payload))
        if replay_history
        else current_issues
    )
    n6_issues = _list_of_mappings(cycle_trace.get("n6_validation_issues"))
    if _canonical_json(actual_n6_issues) != _canonical_json(n6_issues):
        issues.append({"code": "smoke_n6_validation_receipt_drift"})
    unexpected_n6_issues = [
        item
        for item in actual_n6_issues
        if str(item.get("code")) != "positive_cycle_denominator_missing"
    ]
    if unexpected_n6_issues:
        issues.append(
            {
                "code": "smoke_terminal_not_honest",
                "unexpected_n6_issues": unexpected_n6_issues,
            }
        )
    promotion = run.promotion_port
    promotion_receipts = tuple(promotion.receipts)
    if (
        promotion.status != "not_promoted"
        or promotion.reason != "verification_n9_sequence_non_consumer"
        or not promotion_receipts
        or any(
            _mapping(_mapping(receipt).get("confidence_ledger_projection")).get(
                "authority_provenance"
            )
            != "verification"
            or _mapping(receipt).get("consumer_promotable") is not False
            for receipt in promotion_receipts
        )
    ):
        issues.append({"code": "smoke_promotion_verification_boundary_invalid"})
    has_known_gap = any(
        str(item.get("code")) == "positive_cycle_denominator_missing" for item in actual_n6_issues
    )
    if has_known_gap and not bool(_mapping(cycle_trace.get("known_runtime_gap")).get("present")):
        issues.append({"code": "smoke_known_gap_not_disclosed"})
    if replay_history and current_issues:
        issue: dict[str, Any] = {
            "code": "smoke_n6_current_validation_failed",
            "issues": current_issues,
        }
        if len(issues) == issue_count and not actual_n6_issues:
            issue["historical_replay"] = {
                "status": "pass",
                "predicate": "recomputed",
                "trace_content_hash": cycle_trace["trace_content_hash"],
            }
        issues.append(issue)


def _validate_stage_1_cycle_receipts(
    root: Path,
    pack: Mapping[str, Any],
    cycle_trace: Mapping[str, Any],
    gaps: Mapping[str, Any],
    issues: list[dict[str, Any]],
    *,
    expected_source_freeze: str | None = None,
) -> None:
    """Cross-check every Stage-1 receipt against persisted native owner evidence."""

    stages = _mapping(cycle_trace.get("stage_attempts"))
    generation = _mapping(stages.get("generation"))
    grounding = _mapping(stages.get("grounding"))
    world = _mapping(stages.get("world_model"))
    terminal = _mapping(stages.get("cycle_terminal"))
    capture = _mapping(cycle_trace.get("n4_owner_capture"))
    projection = _mapping(capture.get("owner_result_projection"))
    computed_capture_hash = _hash(
        {key: value for key, value in capture.items() if key != "recording_content_hash"}
    )
    if capture.get("recording_content_hash") != computed_capture_hash:
        issues.append({"code": "n4_owner_capture_content_hash_mismatch"})
    responses = _list_of_mappings(capture.get("responses"))
    if not responses or any(
        not isinstance(response.get("raw_response"), str)
        or response.get("raw_response_hash") != _hash(str(response.get("raw_response") or ""))
        for response in responses
    ):
        issues.append({"code": "n4_owner_capture_raw_response_hash_mismatch"})
    response_prompt_hashes = [str(response.get("prompt_hash") or "") for response in responses]
    if response_prompt_hashes != _list_of_strings(projection.get("exact_call_prompt_hashes")):
        issues.append({"code": "n4_owner_capture_prompt_hash_denominator_mismatch"})
    response_raw_hashes = [str(response.get("raw_response_hash") or "") for response in responses]
    if response_raw_hashes != _list_of_strings(projection.get("raw_response_hashes")):
        issues.append({"code": "n4_owner_capture_response_denominator_mismatch"})
    journal = _mapping(capture.get("journal_receipt"))
    journal_rows = _list_of_mappings(journal.get("call_evidence_rows"))
    if (
        journal.get("status") != "journaled_before_artifact_write"
        or int(journal.get("journal_entry_count") or 0) != len(responses)
        or journal.get("stable_journal_projection_content_hash") != _hash(journal_rows)
    ):
        issues.append({"code": "n4_owner_capture_journal_receipt_invalid"})

    components = _mapping(pack.get("components"))
    addressing = _mapping(pack.get("content_addressing"))
    lever_entries = _list_of_mappings(_mapping(components.get("lever_vocabulary")).get("entries"))
    expected_levers = {str(entry.get("lever_id") or "") for entry in lever_entries}
    expected_entry_hashes = {str(entry.get("entry_content_hash") or "") for entry in lever_entries}
    prompt_levers = set(_list_of_strings(projection.get("prompt_slice_operator_kinds")))
    proposed = _list_of_mappings(projection.get("proposed_interventions"))
    proposed_levers = {str(row.get("operator_kind") or "") for row in proposed}
    if (
        projection.get("status") != "generated"
        or not all(
            bool(projection.get(field))
            for field in ("draft_present", "trinity_bundle_present", "critique_present")
        )
        or int(projection.get("degraded_artifact_count") or 0) != 0
    ):
        issues.append({"code": "n4_owner_generation_not_real"})
    if prompt_levers != expected_levers:
        issues.append({"code": "n4_owner_prompt_lever_denominator_mismatch"})
    if not proposed_levers or not proposed_levers.issubset(expected_levers):
        issues.append({"code": "n4_owner_proposal_not_pack_bound"})
    if generation.get("generation_channel") != "n4_owner":
        issues.append({"code": "cycle_generation_fell_back_from_n4_owner"})
    if generation.get("prompt_slice_operator_kinds") != projection.get(
        "prompt_slice_operator_kinds"
    ) or generation.get("exact_formalizer_input_hashes") != projection.get(
        "exact_formalizer_input_hashes"
    ):
        issues.append({"code": "stage_generation_receipt_drift"})
    if generation.get("lever_source_hash") != addressing.get("substrate_input_content_hash"):
        issues.append({"code": "stage_generation_lever_source_drift"})
    if generation.get("n4_owner_capture_content_hash") != capture.get("recording_content_hash"):
        issues.append({"code": "stage_generation_capture_ref_drift"})

    selected_disposition = next(
        (
            row
            for row in _list_of_mappings(projection.get("grounding_dispositions"))
            if str(row.get("proposal_id") or "") == str(grounding.get("proposal_id") or "")
        ),
        None,
    )
    if selected_disposition is None:
        issues.append({"code": "stage_grounding_disposition_unresolved"})
    else:
        resolution_payload = _mapping(selected_disposition.get("lever_resolution"))
        try:
            resolution = InterventionLeverRefusal.model_validate(resolution_payload)
        except ValueError:
            issues.append({"code": "stage_grounding_lever_refusal_invalid"})
        else:
            if (
                grounding.get("disposition") != selected_disposition.get("disposition")
                or grounding.get("raw_candidate_hash")
                != selected_disposition.get("raw_candidate_hash")
                or grounding.get("candidate_entry_content_hash")
                != resolution.candidate_entry_content_hash
                or grounding.get("lever_resolution_content_hash") != resolution.content_hash
                or grounding.get("lever_resolution_status") != resolution.status
            ):
                issues.append({"code": "stage_grounding_receipt_drift"})
            if resolution.candidate_entry_content_hash not in expected_entry_hashes:
                issues.append({"code": "stage_grounding_pack_entry_unresolved"})
            if resolution.substrate_input_content_hash != addressing.get(
                "substrate_input_content_hash"
            ):
                issues.append({"code": "stage_grounding_substrate_ref_drift"})
            if resolution.world_model_record_content_hash != cycle_trace.get(
                "world_model_record_content_hash"
            ):
                issues.append({"code": "stage_grounding_wmr_ref_drift"})

    run_cycles = _list_of_mappings(_mapping(cycle_trace.get("generation_cycle_run")).get("cycles"))
    if not run_cycles:
        issues.append({"code": "stage_cycle_terminal_missing"})
    else:
        cycle = run_cycles[0]
        disposition_kind = str(grounding.get("disposition") or "")
        try:
            expected_terminal = expected_cycle_terminal_for_disposition(disposition_kind)
        except ValueError:
            issues.append({"code": "stage_grounding_disposition_unknown"})
        else:
            if (
                terminal.get("terminal_kind") != expected_terminal
                or cycle.get("terminal_kind") != expected_terminal
            ):
                issues.append({"code": "stage_cycle_terminal_receipt_drift"})
    world_identity_evidence = _recompute_stage_world_identity_evidence(
        stages,
        cycle_trace=cycle_trace,
    )
    if (
        world_identity_evidence == "unresolved"
        or world.get("identity_evidence_kind") != world_identity_evidence
    ):
        issues.append({"code": "stage_world_model_identity_receipt_missing"})

    try:
        baseline_diff = recompute_baseline_diff(
            cycle_trace,
            load_committed_baseline(root),
        )
    except (RuntimeError, ValueError, json.JSONDecodeError) as exc:
        issues.append({"code": "stage_baseline_diff_unavailable", "error": str(exc)})
    else:
        if cycle_trace.get("baseline_diff") != baseline_diff:
            issues.append({"code": "stage_baseline_diff_drift"})
        if baseline_diff.get("materially_deeper") is not True:
            issues.append({"code": "stage_baseline_not_materially_deeper"})

    trace_triage = {
        str(row.get("gap_id") or ""): row
        for row in _list_of_mappings(cycle_trace.get("gap_triage"))
    }
    gap_records = {str(row.get("gap_id") or ""): row for row in _list_of_mappings(gaps.get("gaps"))}
    expected_closed = {
        "s0_to_n4_l6_bridge_missing",
        "s0_to_n5_wmr_bridge_missing",
        "s0_to_l6_world_slot_bridge_missing",
    }
    n8_transport_evidence = _n8_transport_gap_closure_from_root(
        root,
        expected_education_covariates=tuple(
            sorted(
                str(row.get("canonical_var") or "")
                for row in _list_of_mappings(
                    _mapping(_mapping(pack.get("components")).get("transport_context")).get(
                        "covariates"
                    )
                )
                if row.get("canonical_var")
            )
        ),
        expected_source_freeze=expected_source_freeze,
    )
    if n8_transport_evidence.get("closed") is True:
        expected_closed.add("n8_transport_tuple_hardcode")
        trace_n8 = _mapping(trace_triage.get("n8_transport_tuple_hardcode"))
        gap_n8 = _mapping(gap_records.get("n8_transport_tuple_hardcode"))
        recorded_n8 = _mapping(
            _mapping(gap_n8.get("owner_evidence")).get("stage_2_behavioral_receipt")
        )
        if (
            trace_n8.get("receipt_ref") != n8_transport_evidence.get("receipt_ref")
            or recorded_n8 != n8_transport_evidence
        ):
            issues.append({"code": "n8_transport_gap_receipt_drift"})
    try:
        n6_validation_evidence = _n6_single_terminal_gap_closure(
            GenerationCycleRun.model_validate(_mapping(cycle_trace.get("generation_cycle_run"))),
            comparison_plan=_cycle_trace_plan_from_manifest(cycle_trace).relative_to(
                ("generation_cycle_run",)
            ),
        )
    except (TypeError, ValueError) as exc:
        issues.append(
            {
                "code": "n6_single_terminal_gap_receipt_unavailable",
                "error": str(exc),
            }
        )
    else:
        if n6_validation_evidence.get("closed") is True:
            expected_closed.add("n6_single_terminal_validation_gap")
        trace_n6 = _mapping(trace_triage.get("n6_single_terminal_validation_gap"))
        gap_n6 = _mapping(gap_records.get("n6_single_terminal_validation_gap"))
        recorded_n6 = _mapping(
            _mapping(gap_n6.get("owner_evidence")).get("stage_3_behavioral_receipt")
        )
        if (
            trace_n6.get("receipt_ref") != n6_validation_evidence.get("receipt_ref")
            or recorded_n6 != n6_validation_evidence
        ):
            issues.append({"code": "n6_single_terminal_gap_receipt_drift"})
    for gap_id in GAP_WITNESS_SPECS:
        expected_status = "closed" if gap_id in expected_closed else "typed_residual"
        if (
            _mapping(trace_triage.get(gap_id)).get("status") != expected_status
            or _mapping(gap_records.get(gap_id)).get("status") != expected_status
        ):
            issues.append({"code": "stage_gap_triage_drift", "gap_id": gap_id})


def _validate_zero_engine_code(
    root: Path, pack: Mapping[str, Any], issues: list[dict[str, Any]]
) -> None:
    scope = _mapping(pack.get("zero_engine_code"))
    scope_semantics = scope.get("scope_semantics")
    base = scope.get("task_base_commit")
    proof_head = scope.get("proof_head_commit")
    recorded_paths = _list_of_strings(scope.get("changed_paths"))
    recorded = _list_of_strings(scope.get("changed_engine_paths"))
    recorded_out_of_scope = _list_of_strings(scope.get("out_of_scope_paths"))
    if proof_head != N10A_PROOF_HEAD_COMMIT:
        issues.append(
            {
                "code": "historical_receipt_rebased_to_moving_head",
                "recorded_proof_head": proof_head,
                "expected_proof_head": N10A_PROOF_HEAD_COMMIT,
            }
        )
    if base != N10A_BASE_COMMIT:
        issues.append(
            {
                "code": "historical_receipt_base_commit_drift",
                "recorded_base": base,
                "expected_base": N10A_BASE_COMMIT,
            }
        )
    literal_commits = all(
        isinstance(value, str)
        and len(value) == 40
        and all(character in "0123456789abcdef" for character in value)
        for value in (base, proof_head)
    )
    if (
        scope_semantics != "historical_commit_range"
        or not literal_commits
        or base != N10A_BASE_COMMIT
        or proof_head != N10A_PROOF_HEAD_COMMIT
    ):
        issues.append(
            {
                "code": "diff_scope_unverifiable",
                "scope_semantics": scope_semantics,
                "task_base_commit": base,
                "proof_head_commit": proof_head,
            }
        )
    try:
        if _git(root, "merge-base", N10A_BASE_COMMIT, N10A_PROOF_HEAD_COMMIT) != N10A_BASE_COMMIT:
            issues.append({"code": "historical_receipt_base_not_ancestor"})
            return
        if _git(root, "merge-base", N10A_PROOF_HEAD_COMMIT, "HEAD") != N10A_PROOF_HEAD_COMMIT:
            issues.append({"code": "historical_receipt_proof_head_not_ancestor"})
            return
        actual_paths = _historical_task_changed_paths(
            root,
            base=N10A_BASE_COMMIT,
            proof_head=N10A_PROOF_HEAD_COMMIT,
        )
    except RuntimeError as exc:
        issues.append({"code": "diff_scope_unverifiable", "error": str(exc)})
        return
    actual = [path for path in actual_paths if path.startswith("src/polisyos/")]
    actual_out_of_scope = [path for path in actual_paths if not _task_scope_path_allowed(path)]
    if recorded_paths != actual_paths:
        issues.append(
            {
                "code": "free_grow_changed_path_receipt_drift",
                "recorded_paths": recorded_paths,
                "actual_paths": actual_paths,
            }
        )
    if recorded_out_of_scope != actual_out_of_scope:
        issues.append(
            {
                "code": "free_grow_scope_receipt_drift",
                "recorded_paths": recorded_out_of_scope,
                "actual_paths": actual_out_of_scope,
            }
        )
    if recorded or actual:
        issues.append(
            {
                "code": "free_grow_violated_by_code_change",
                "recorded_paths": recorded,
                "actual_paths": actual,
            }
        )
    if recorded_out_of_scope or actual_out_of_scope:
        issues.append(
            {
                "code": "free_grow_violated_by_scope_change",
                "recorded_paths": recorded_out_of_scope,
                "actual_paths": actual_out_of_scope,
            }
        )


def _n8_first_vertical_transport_projection(
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Resolve the acyclic N8 first-vertical transport evidence projection."""

    proofs = _mapping(payload.get("transport_component_proofs"))
    first_vertical = _mapping(proofs.get("first_vertical"))
    if not first_vertical:
        raise ValueError("n8_first_vertical_transport_proof_missing")
    required = _list_of_strings(first_vertical.get("required_target_data"))
    if required != sorted(set(required)):
        raise ValueError("n8_first_vertical_transport_covariates_invalid")
    required_text = (
        "schema_version",
        "rule_version",
        "domain_role",
        "domain",
        "design_problem_ref",
        "candidate_id",
        "candidate_content_hash",
        "data_owner",
        "context_source",
        "cycle_substrate_context_content_hash",
        "context_binding_hash",
        "world_model_record_id",
        "world_model_record_content_hash",
        "query_treatment",
        "query_outcome",
    )
    if any(not str(first_vertical.get(field) or "") for field in required_text):
        raise ValueError("n8_first_vertical_transport_proof_incomplete")
    if first_vertical.get("domain_role") != "first_vertical":
        raise ValueError("n8_first_vertical_transport_role_mismatch")
    expected_hash = _hash(
        {key: value for key, value in first_vertical.items() if key != "proof_content_hash"}
    )
    if first_vertical.get("proof_content_hash") != expected_hash:
        raise ValueError("n8_first_vertical_transport_proof_hash_mismatch")
    refusal = _mapping(first_vertical.get("typed_refusal"))
    if (
        first_vertical.get("component_scope_only") is not True
        or first_vertical.get("production_value_eligible") is not False
        or first_vertical.get("value_gate_receipt") is not None
        or first_vertical.get("outcome_kind") != "typed_refusal"
        or refusal.get("code") != "acquire_data:transport_context_unresolved"
        or first_vertical.get("transport_covariates") != []
        or required
        or first_vertical.get("selection_diagram_content_hash") is not None
        or first_vertical.get("selection_nodes") != []
        or first_vertical.get("transport_receipt") is not None
        or first_vertical.get("transport_result_content_hash") is not None
    ):
        raise ValueError("n8_first_vertical_transport_proof_incoherent")
    return {
        "schema_version": str(first_vertical["schema_version"]),
        "rule_version": str(first_vertical["rule_version"]),
        "domain_role": "first_vertical",
        "domain": str(first_vertical["domain"]),
        "design_problem_ref": str(first_vertical["design_problem_ref"]),
        "candidate_id": str(first_vertical["candidate_id"]),
        "candidate_content_hash": str(first_vertical["candidate_content_hash"]),
        "data_owner": str(first_vertical["data_owner"]),
        "context_source": str(first_vertical["context_source"]),
        "required_target_data": required,
        "outcome_kind": "typed_refusal",
        "typed_refusal_code": str(refusal["code"]),
        "transport_comparison_status": ("not_evaluated_first_vertical_context_unresolved"),
        "cycle_substrate_context_content_hash": str(
            first_vertical["cycle_substrate_context_content_hash"]
        ),
        "context_binding_hash": str(first_vertical["context_binding_hash"]),
        "world_model_record_id": str(first_vertical["world_model_record_id"]),
        "world_model_record_content_hash": str(first_vertical["world_model_record_content_hash"]),
        "query_treatment": str(first_vertical["query_treatment"]),
        "query_outcome": str(first_vertical["query_outcome"]),
        "selection_diagram_content_hash": None,
        "proof_content_hash": str(first_vertical["proof_content_hash"]),
    }


def _n8_transport_gap_closure(
    payload: Mapping[str, Any],
    *,
    expected_education_covariates: Sequence[str],
    expected_source_freeze: str | None,
) -> dict[str, Any]:
    """Recompute whether N8 closed the pack transport bridge generically."""

    from tools.quality.validation import check_layer3_gy_value_gate_contract as n8

    if "catalog_dependency_authority" in payload and expected_source_freeze is None:
        return {
            "closed": False,
            "reason_code": "n8_expected_source_freeze_not_supplied",
            "receipt_ref": None,
        }
    validation = n8.validate_payload_result(
        payload,
        expected_source_freeze=expected_source_freeze,
    )
    if validation.governing_issues:
        return {
            "closed": False,
            "reason_code": "n8_value_contract_invalid",
            "issue_codes": sorted(
                {
                    str(issue.get("code") or "")
                    for issue in validation.governing_issues
                    if issue.get("code")
                }
            ),
            "receipt_ref": None,
        }
    dependency_authority = payload.get("catalog_dependency_authority")
    if isinstance(dependency_authority, Mapping):
        result_kind = str(dependency_authority.get("result_kind") or "")
        if result_kind == "runtime_cutoff_not_established":
            failure = _mapping(
                _mapping(dependency_authority.get("preflight_refusal")).get("failure")
            )
        else:
            failure = _mapping(dependency_authority.get("failure"))
        failure_code = str(failure.get("failure_code") or "")
        if not failure_code:
            return {
                "closed": False,
                "reason_code": "n8_dependency_authority_cause_missing",
                "result_kind": result_kind,
                "receipt_ref": None,
            }
        return {
            "closed": False,
            "reason_code": failure_code,
            "result_kind": result_kind,
            "predicate_id": failure.get("predicate_id"),
            "predicate_class": failure.get("predicate_class"),
            "receipt_ref": None,
        }
    proofs = _mapping(payload.get("transport_component_proofs"))
    education = _mapping(proofs.get("education"))
    unseen = _mapping(proofs.get("unseen_pack_shape"))
    education_covariates = sorted(
        str(row.get("canonical_var") or "")
        for row in _list_of_mappings(education.get("transport_covariates"))
    )
    expected_covariates = sorted(
        {str(value) for value in expected_education_covariates if str(value)}
    )
    unseen_covariates = sorted(
        str(row.get("canonical_var") or "")
        for row in _list_of_mappings(unseen.get("transport_covariates"))
    )
    if education_covariates != expected_covariates:
        return {
            "closed": False,
            "reason_code": "n8_education_transport_vocabulary_mismatch",
            "education_covariates": education_covariates,
            "expected_education_covariates": expected_covariates,
            "unseen_covariates": unseen_covariates,
            "receipt_ref": None,
        }
    if (
        education.get("outcome_kind") != "transport_receipt"
        or unseen.get("outcome_kind") != "transport_receipt"
        or not unseen_covariates
    ):
        return {
            "closed": False,
            "reason_code": "n8_domain_generic_transport_proof_missing",
            "education_covariates": education_covariates,
            "expected_education_covariates": expected_covariates,
            "unseen_covariates": unseen_covariates,
            "receipt_ref": None,
        }
    receipt_ref = _hash(
        {
            "value_contract_content_hash": payload.get("contract_content_hash"),
            "education_proof_content_hash": education.get("proof_content_hash"),
            "unseen_proof_content_hash": unseen.get("proof_content_hash"),
            "education_covariates": education_covariates,
            "unseen_covariates": unseen_covariates,
        }
    )
    return {
        "closed": True,
        "reason_code": "n8_data_derived_transport_proven",
        "education_covariates": education_covariates,
        "expected_education_covariates": expected_covariates,
        "unseen_covariates": unseen_covariates,
        "value_contract_content_hash": payload.get("contract_content_hash"),
        "education_proof_content_hash": education.get("proof_content_hash"),
        "unseen_proof_content_hash": unseen.get("proof_content_hash"),
        "receipt_ref": receipt_ref,
    }


def _n8_transport_gap_closure_from_root(
    root: Path,
    *,
    expected_education_covariates: Sequence[str],
    expected_source_freeze: str | None,
) -> dict[str, Any]:
    """Load the frozen N8 contract and fail closed when it is unavailable."""

    path = root / "architecture/policy_design_case/layer3_gy_value_gate_contract.json"
    if not path.exists():
        return {
            "closed": False,
            "reason_code": "n8_value_contract_missing",
            "receipt_ref": None,
        }
    return _n8_transport_gap_closure(
        _read_json(path),
        expected_education_covariates=expected_education_covariates,
        expected_source_freeze=expected_source_freeze,
    )


def _source_projection_content_hash(
    repo_root: Path,
    source_path: Path,
    projection: Mapping[str, Any],
) -> str:
    """Bind a semantic projection to repo-relative source identity."""

    return _hash(
        {
            "repo_relative_path": _repo_relative(source_path, repo_root),
            "projection_kind": "n8_first_vertical_transport.v1",
            "projection": projection,
        }
    )


def _first_vertical_comparator(root: Path) -> dict[str, Any]:
    pinned_path = root / "architecture/policy_design_case/layer3_gx_pinned_request.json"
    value_path = root / "architecture/policy_design_case/layer3_gy_value_gate_contract.json"
    data_path = (
        root / "architecture/policy_design_case/layer3_gy_data_state_substrate_contract.json"
    )
    pinned = _read_json(pinned_path)
    value = _read_json(value_path)
    data = _read_json(data_path)
    value_projection = _n8_first_vertical_transport_projection(value)
    g2 = _mapping(pinned.get("g2_request"))
    outcomes = {
        str(g2.get("effect", "")).rsplit(".", 1)[-1],
    }
    case_ids = _list_of_strings(
        _mapping(_mapping(data.get("behavioral_checks")).get("l1_l5_honesty")).get("case_ids")
    )
    for case_id in case_ids:
        if case_id.startswith("l1_") and case_id.endswith("_available"):
            outcomes.add(case_id.removeprefix("l1_").removesuffix("_available"))
    covariates = list(value_projection["required_target_data"])
    levers = sorted(
        {
            str(g2.get("cause")),
            *(
                str(item.get("g2_variable_ref"))
                for item in _list_of_mappings(pinned.get("requested_constructs"))
                if item.get("role") == "cause"
            ),
        }
    )
    return {
        "case_id": pinned.get("case_id"),
        "source_hashes": {
            _repo_relative(pinned_path, root): _source_content_hash(root, pinned_path),
            _repo_relative(value_path, root): _source_projection_content_hash(
                root,
                value_path,
                value_projection,
            ),
            _repo_relative(data_path, root): _source_content_hash(root, data_path),
        },
        "source_hash_kinds": {
            _repo_relative(pinned_path, root): "full_file_content.v1",
            _repo_relative(value_path, root): (
                "semantic_projection:n8_first_vertical_transport.v1"
            ),
            _repo_relative(data_path, root): "full_file_content.v1",
        },
        "outcome_canonical_vars": sorted(item for item in outcomes if item),
        "method_family": str(g2.get("data_modality")),
        "transport_covariates": covariates,
        "transport_comparison_status": value_projection["transport_comparison_status"],
        "lever_vocabulary": [item for item in levers if item],
    }


def _first_vertical_control_instrument(root: Path) -> str:
    """Select the overlap-control instrument from the bound first-vertical comparator."""

    instruments = _list_of_strings(_first_vertical_comparator(root).get("lever_vocabulary"))
    if not instruments:
        raise ValueError("first_vertical_comparator_lever_vocabulary_missing")
    return instruments[0]


def _run_query(
    path: Path,
    query_id: str,
    sql: str,
    parameters: Sequence[Any],
    query_timings: dict[str, float],
) -> dict[str, Any]:
    started = time.monotonic()
    con = duckdb.connect(str(path), read_only=True)
    try:
        cursor = con.execute(sql, list(parameters))
        columns = [str(item[0]) for item in cursor.description]
        rows = [_json_row(dict(zip(columns, row, strict=True))) for row in cursor.fetchall()]
    finally:
        con.close()
    query_timings[query_id] = round(max(0.0, time.monotonic() - started), 6)
    return {
        "query_id": query_id,
        "owner": "duckdb_read_only",
        "sql": sql,
        "parameters": _json_value(list(parameters)),
        "query_content_hash": _hash({"sql": sql, "parameters": _json_value(list(parameters))}),
        "rows": rows,
        "response_content_hash": _hash(rows),
    }


def _historical_task_changed_paths(
    root: Path,
    *,
    base: str,
    proof_head: str,
) -> list[str]:
    """Return only paths committed in the immutable historical proof range."""

    git_prefix = _git(root, "rev-parse", "--show-prefix")
    committed = _git(root, "diff", "--name-only", f"{base}..{proof_head}")
    paths = {
        _project_relative_git_path(path, git_prefix)
        for path in committed.splitlines()
        if path.strip()
    }
    return sorted(paths)


def _historical_n10a_git_json(repo_root: str, output: str) -> str:
    """Read an exact N10a proof-head blob from the ordinary source checkout."""
    root = Path(repo_root)
    git_prefix = _git(root, "rev-parse", "--show-prefix")
    historical_path = f"{git_prefix}{output}" if git_prefix else output
    return _git(
        root,
        "show",
        f"{N10A_PROOF_HEAD_COMMIT}:{historical_path}",
    )


@lru_cache(maxsize=4)
def _historical_n10a_pack_json(repo_root: str) -> str:
    return _historical_n10a_git_json(repo_root, PACK_OUTPUT)


def _historical_n10a_pack_payload(root: Path) -> dict[str, Any]:
    """Resolve and fully hash-verify the immutable N10a proof-head pack."""

    installed = installed_universality_history(root, N10A_PROOF_HEAD_COMMIT, PACK_OUTPUT)
    raw = _historical_n10a_pack_json(root.resolve().as_posix()) if installed is None else installed
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("historical N10a pack is not valid JSON") from exc
    issues: list[dict[str, Any]] = []
    _validate_artifact_hash(payload, "manifest_content_hash", issues)
    if issues:
        raise RuntimeError(f"historical N10a pack hash invalid: {issues}")
    return payload


def _historical_n10a_pack_content_hash(root: Path) -> str:
    """Resolve and verify the immutable N10a proof-head pack identity."""

    payload = _historical_n10a_pack_payload(root)
    content_hash = str(payload.get("manifest_content_hash") or "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", content_hash):
        raise RuntimeError("historical N10a pack content hash missing")
    return content_hash


@lru_cache(maxsize=4)
def _historical_n10a_l2_query_evidence(
    repo_root: str,
) -> HistoricalL2QueryEvidence:
    """Resolve the selected L2 query from the immutable N10a census receipt."""

    return _parse_historical_n10a_l2_query_evidence(
        _historical_n10a_git_json(repo_root, CENSUS_OUTPUT)
    )


def _parse_historical_n10a_l2_query_evidence(raw: str) -> HistoricalL2QueryEvidence:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("historical N10a census is not valid JSON") from exc
    issues: list[dict[str, Any]] = []
    _validate_artifact_hash(payload, "census_content_hash", issues)
    if issues:
        raise RuntimeError(f"historical N10a census hash invalid: {issues}")
    return _verified_l2_query_evidence(payload, context="historical N10a")


def _verified_l2_query_evidence(
    payload: Mapping[str, Any],
    *,
    context: str,
) -> HistoricalL2QueryEvidence:
    """Recompute one census L2 receipt and its selected-row projection."""

    candidate_id = str(_mapping(payload.get("decision")).get("chosen_candidate") or "")
    candidate_query = _mapping(
        _mapping(_mapping(payload.get("candidates")).get(candidate_id)).get("l2_scholar_kg")
    )
    query_id = str(candidate_query.get("query_id") or "")
    query_content_hash = str(candidate_query.get("query_content_hash") or "")
    response_content_hash = str(candidate_query.get("response_content_hash") or "")
    if (
        not candidate_id
        or not query_id
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", query_content_hash)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", response_content_hash)
    ):
        raise RuntimeError(f"{context} census L2 query evidence is incomplete")

    owner_query = _mapping(_mapping(payload.get("owner_queries")).get(query_id))
    owner_rows = _list_of_mappings(owner_query.get("rows"))
    matching_rows = [
        row for row in owner_rows if str(row.get("candidate_id") or "") == candidate_id
    ]
    candidate_row = {
        key: value
        for key, value in candidate_query.items()
        if key
        not in {
            "query_id",
            "query_content_hash",
            "response_content_hash",
            "owner_query_source_ref",
        }
    }
    recomputed_query_hash = _hash(
        {
            "sql": owner_query.get("sql"),
            "parameters": _json_value(owner_query.get("parameters")),
        }
    )
    recomputed_response_hash = _hash(owner_rows)
    if (
        owner_query.get("query_id") != query_id
        or owner_query.get("query_content_hash") != query_content_hash
        or owner_query.get("response_content_hash") != response_content_hash
        or recomputed_query_hash != query_content_hash
        or recomputed_response_hash != response_content_hash
        or len(matching_rows) != 1
        or matching_rows[0] != candidate_row
    ):
        raise RuntimeError(f"{context} owner query receipt is inconsistent")

    owner_path = str(_mapping(payload.get("owner_paths")).get("l2_scholar_kg") or "")
    lexical_owner_path = Path(owner_path)
    if not owner_path or lexical_owner_path.is_absolute() or ".." in lexical_owner_path.parts:
        raise RuntimeError(f"{context} L2 owner path is not repo-relative")
    owner_query_source_ref = "repo://" + lexical_owner_path.as_posix()
    return HistoricalL2QueryEvidence(
        candidate_id=candidate_id,
        query_id=query_id,
        query_content_hash=query_content_hash,
        response_content_hash=response_content_hash,
        owner_query_source_ref=owner_query_source_ref,
    )


def _project_relative_git_path(path: str, git_prefix: str) -> str:
    """Strip the caller's Git subdirectory prefix from a path, when present."""

    return path.removeprefix(git_prefix) if git_prefix else path


def _task_scope_path_allowed(path: str) -> bool:
    """Return whether a changed path belongs to this data-only task surface."""

    return path in _TASK_SCOPE_ALLOWED_EXACT or path.startswith(_TASK_SCOPE_ALLOWED_PREFIXES)


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        check=False,
        text=True,
        capture_output=True,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "git command failed")
    return result.stdout.strip()


def _resolve_gap_witness(root: Path, spec: GapWitnessSpec) -> dict[str, Any]:
    """Recompute one exact source seam without binding its checkout location."""

    source_path = _source_path_from_repo_relative(root, spec.source_path)
    if not source_path.is_file():
        raise GapWitnessTargetMissingError(
            f"gap witness source is absent: {spec.source_path}::{spec.symbol}"
        )
    source_text = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source_text)
    targets = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == spec.symbol
    ]
    if len(targets) != 1:
        raise GapWitnessTargetMissingError(
            f"gap witness target must resolve exactly once: {spec.source_path}::{spec.symbol}"
        )
    target = targets[0]
    segment = ast.get_source_segment(source_text, target)
    if not segment:
        raise GapWitnessTargetMissingError(
            f"gap witness target has no source segment: {spec.source_path}::{spec.symbol}"
        )
    canonical_path = _canonical_repo_relative_path(root, source_path)
    return {
        "source_path": canonical_path,
        "symbol": spec.symbol,
        "segment_content_hash": _hash(
            {
                "repo_relative_path": canonical_path,
                "symbol": spec.symbol,
                "source": segment,
            }
        ),
        "observed_call_names": sorted(
            {_call_name(node.func) for node in ast.walk(target) if isinstance(node, ast.Call)}
        ),
    }


def _call_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_call_name(node.value)}.{node.attr}"
    return "<dynamic>"


def _load_frozen_bundle(root: Path) -> dict[str, Any]:
    return {
        "census": _read_json(root / CENSUS_OUTPUT),
        "pack": _read_json(root / PACK_OUTPUT),
        "smoke_problem": _read_json(root / SMOKE_PROBLEM_OUTPUT),
        "cycle_trace": _read_json(root / CYCLE_TRACE_OUTPUT),
        "gaps": _read_json(root / GAP_REPORT_OUTPUT),
    }


def _prepare_artifact_write_transitions(
    bundle: Mapping[str, Any],
    root: Path,
) -> list[dict[str, Any]]:
    """Validate and account for the complete five-output legacy transition.

    Every existing artifact must first prove its old self-identity. Census and
    the smoke problem admit only an equal semantic identity (ordinary volatile
    leaves may already have been reconciled). The cycle trace is reconciled by
    its producer-bound comparison plan. Pack and gap records are declared-live
    derivatives whose complete leaf deltas are returned for the caller's
    predeclared-delta gate; they are never silently treated as reconciled.
    """

    receipts: list[dict[str, Any]] = []
    for relative_path, bundle_key, hash_field, mode in _ARTIFACT_WRITE_SPECS:
        path = root / relative_path
        if not path.is_file():
            raise ValueError(f"n10a_frozen_artifact_missing:{relative_path}")
        frozen = _read_json(path)
        live = _mapping(bundle.get(bundle_key))
        frozen_issues: list[dict[str, Any]] = []
        _validate_artifact_hash(frozen, hash_field, frozen_issues)
        if frozen_issues:
            raise ValueError(
                "n10a_frozen_artifact_integrity_failed:"
                + relative_path
                + ":"
                + ",".join(sorted(str(issue.get("code")) for issue in frozen_issues))
            )
        live_issues: list[dict[str, Any]] = []
        _validate_artifact_hash(live, hash_field, live_issues)
        if live_issues:
            raise ValueError(
                "n10a_live_artifact_integrity_failed:"
                + relative_path
                + ":"
                + ",".join(sorted(str(issue.get("code")) for issue in live_issues))
            )
        if mode == "exact_or_operational_reconciled" and (
            frozen.get(hash_field) != live.get(hash_field)
        ):
            raise ValueError(f"n10a_fixed_member_semantic_drift:{relative_path}")
        changed_leaves = _changed_leaf_pointers(frozen, live)
        receipts.append(
            {
                "changed_leaf_count": len(changed_leaves),
                "changed_leaves": changed_leaves,
                "legacy_content_hash": frozen.get(hash_field),
                "live_content_hash": live.get(hash_field),
                "mode": mode,
                "output": relative_path,
            }
        )
    if tuple(receipt["output"] for receipt in receipts) != ARTIFACT_OUTPUTS:
        raise ValueError("n10a_artifact_transition_denominator_drift")
    return receipts


def _artifact_write_transition_manifest(
    root: Path,
    transitions: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Return the source-bound manifest that must be approved before writing."""

    _require_n10a_source_scope_clean(root)
    payload: dict[str, Any] = {
        "schema_version": _WRITE_TRANSITION_SCHEMA_VERSION,
        "source_head": _git(root, "rev-parse", "HEAD"),
        "source_scope_content_hash": _n10a_source_scope_content_hash(root),
        "artifacts": [{str(key): value for key, value in row.items()} for row in transitions],
    }
    payload["manifest_content_hash"] = _hash(payload)
    return _parse_artifact_write_transition_manifest(payload)


def _parse_artifact_write_transition_manifest(value: object) -> dict[str, Any]:
    """Strictly parse one complete, source-bound five-output expectation."""

    if not isinstance(value, Mapping) or set(value) != {
        "artifacts",
        "manifest_content_hash",
        "schema_version",
        "source_head",
        "source_scope_content_hash",
    }:
        raise ValueError("n10a_expected_transition_manifest_invalid")
    source_head = value.get("source_head")
    source_scope_content_hash = value.get("source_scope_content_hash")
    rows = value.get("artifacts")
    if (
        value.get("schema_version") != _WRITE_TRANSITION_SCHEMA_VERSION
        or not isinstance(source_head, str)
        or re.fullmatch(r"[0-9a-f]{40}", source_head) is None
        or not isinstance(source_scope_content_hash, str)
        or re.fullmatch(r"sha256:[0-9a-f]{64}", source_scope_content_hash) is None
        or not isinstance(rows, list)
        or len(rows) != len(_ARTIFACT_WRITE_SPECS)
    ):
        raise ValueError("n10a_expected_transition_manifest_invalid")
    parsed_rows: list[dict[str, Any]] = []
    for row, spec in zip(rows, _ARTIFACT_WRITE_SPECS, strict=True):
        if not isinstance(row, Mapping) or set(row) != {
            "changed_leaf_count",
            "changed_leaves",
            "legacy_content_hash",
            "live_content_hash",
            "mode",
            "output",
        }:
            raise ValueError("n10a_expected_transition_manifest_invalid")
        leaves = row.get("changed_leaves")
        legacy_hash = row.get("legacy_content_hash")
        live_hash = row.get("live_content_hash")
        if (
            row.get("output") != spec[0]
            or row.get("mode") != spec[3]
            or not isinstance(leaves, list)
            or any(not isinstance(leaf, str) or not leaf.startswith("/") for leaf in leaves)
            or leaves != sorted(set(leaves))
            or type(row.get("changed_leaf_count")) is not int
            or row.get("changed_leaf_count") != len(leaves)
            or not isinstance(legacy_hash, str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", legacy_hash) is None
            or not isinstance(live_hash, str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", live_hash) is None
        ):
            raise ValueError("n10a_expected_transition_manifest_invalid")
        parsed_rows.append({str(key): item for key, item in row.items()})
    payload = {
        "schema_version": _WRITE_TRANSITION_SCHEMA_VERSION,
        "source_head": source_head,
        "source_scope_content_hash": source_scope_content_hash,
        "artifacts": parsed_rows,
    }
    expected_hash = _hash(payload)
    if value.get("manifest_content_hash") != expected_hash:
        raise ValueError("n10a_expected_transition_manifest_hash_drift")
    return {**payload, "manifest_content_hash": expected_hash}


def _require_n10a_source_scope_clean(root: Path) -> None:
    """Reject tracked or untracked source/tool drift before measuring or writing."""

    drift = _git(
        root,
        "status",
        "--porcelain",
        "--untracked-files=all",
        "--",
        "src/polisyos",
        "tools",
    )
    if drift:
        raise ValueError("n10a_source_scope_not_clean")


def _n10a_source_scope_content_hash(root: Path) -> str:
    """Bind all importable source/tool bytes, including an untracked shadow file."""

    digest = hashlib.sha256()
    file_count = 0
    for source_root in (root / "src" / "polisyos", root / "tools"):
        for path in sorted(source_root.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
                continue
            relative = path.relative_to(root).as_posix().encode("utf-8")
            content = path.read_bytes()
            digest.update(len(relative).to_bytes(8, "big"))
            digest.update(relative)
            digest.update(len(content).to_bytes(8, "big"))
            digest.update(content)
            file_count += 1
    if file_count == 0:
        raise ValueError("n10a_source_scope_empty")
    return "sha256:" + digest.hexdigest()


def _changed_leaf_pointers(previous: object, current: object) -> list[str]:
    """Return every changed scalar/empty-container leaf as a canonical pointer."""

    missing = object()
    changed: list[str] = []

    def pointer(path: tuple[str | int, ...]) -> str:
        if not path:
            return "/"
        return "/" + "/".join(str(part).replace("~", "~0").replace("/", "~1") for part in path)

    def leaves(value: object, path: tuple[str | int, ...]) -> None:
        if isinstance(value, Mapping) and value:
            for key in sorted(value, key=str):
                leaves(value[key], (*path, str(key)))
            return
        if isinstance(value, (list, tuple)) and value:
            for index, item in enumerate(value):
                leaves(item, (*path, index))
            return
        changed.append(pointer(path))

    def walk(left: object, right: object, path: tuple[str | int, ...]) -> None:
        if isinstance(left, Mapping) and isinstance(right, Mapping):
            for key in sorted(set(left) | set(right), key=str):
                left_value = left.get(key, missing)
                right_value = right.get(key, missing)
                child_path = (*path, str(key))
                if left_value is missing:
                    leaves(right_value, child_path)
                elif right_value is missing:
                    leaves(left_value, child_path)
                else:
                    walk(left_value, right_value, child_path)
            return
        if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
            for index in range(max(len(left), len(right))):
                if index >= len(left):
                    leaves(right[index], (*path, index))
                elif index >= len(right):
                    leaves(left[index], (*path, index))
                else:
                    walk(left[index], right[index], (*path, index))
            return
        if left != right:
            changed.append(pointer(path))

    walk(previous, current, ())
    return sorted(set(changed))


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _source_content_hash(repo_root: Path, source_path: Path) -> str:
    """Hash source text with its canonical repo-relative identity only."""

    canonical_path = _canonical_repo_relative_path(repo_root, source_path)
    return _hash(
        {
            "repo_relative_path": canonical_path,
            "source": source_path.resolve().read_text(encoding="utf-8"),
        }
    )


def _with_content_hash(
    payload: Mapping[str, Any],
    field: str,
    *,
    excluded_fields: Sequence[str] = (),
) -> dict[str, Any]:
    """Add a content hash, optionally excluding declared operational metadata."""

    normalized = {str(key): _json_value(value) for key, value in payload.items() if key != field}
    content_bound = {
        key: value for key, value in normalized.items() if key not in set(excluded_fields)
    }
    return {**normalized, field: _hash(content_bound)}


def _n6_comparison_content_hash(
    payload: Mapping[str, Any],
    plan: GyComparisonProjectionPlan,
) -> str:
    return gy_comparison_content_hash(
        _json_value(payload),
        comparison_plan=plan,
    )


def _cycle_trace_comparison_content_hash(
    payload: Mapping[str, Any],
    plan: GyComparisonProjectionPlan,
) -> str:
    stable = {
        str(key): value
        for key, value in payload.items()
        if key != "trace_content_hash" and key not in _COMPARISON_IDENTITY_FIELDS
    }
    return _n6_comparison_content_hash(stable, plan)


def _set_cycle_trace_comparison_identity(
    payload: dict[str, Any],
    plan: GyComparisonProjectionPlan,
) -> None:
    payload["comparison_admission_manifest"] = plan.manifest
    payload["comparison_projection_schema_version"] = GY_COMPARISON_PROJECTION_SCHEMA_VERSION
    payload["comparison_rule_version"] = GY_VERIFICATION_COMPARISON_RULE_VERSION
    payload["comparison_content_hash"] = _cycle_trace_comparison_content_hash(payload, plan)


def _reconcile_frozen_cycle_trace(
    live: Mapping[str, Any],
    repo_root: Path,
    plan: GyComparisonProjectionPlan,
) -> dict[str, Any]:
    path = repo_root / CYCLE_TRACE_OUTPUT
    if not path.is_file():
        return dict(live)
    frozen = _read_json(path)
    if frozen.get("trace_content_hash") != _hash(
        {
            key: value
            for key, value in frozen.items()
            if key not in {"trace_content_hash", "runtime_metrics"}
        }
    ):
        raise ValueError("gy_cycle_trace_legacy_content_hash_drift")
    if not _frozen_cycle_trace_comparison_identity_admissible(frozen, plan):
        raise ValueError("gy_cycle_trace_comparison_admission_manifest_drift")
    identity_fields = _COMPARISON_IDENTITY_FIELDS | {"trace_content_hash"}
    frozen_body = {key: value for key, value in frozen.items() if key not in identity_fields}
    live_body = {key: value for key, value in live.items() if key not in identity_fields}
    reconciled = plan.preserve_admitted_blocks(frozen_body, live_body)
    if not isinstance(reconciled, dict):  # pragma: no cover - both inputs are mappings
        raise ValueError("gy_cycle_trace_comparison_projection_invalid")
    _set_cycle_trace_comparison_identity(reconciled, plan)
    return _with_content_hash(
        reconciled,
        "trace_content_hash",
        excluded_fields=("runtime_metrics",),
    )


def _frozen_cycle_trace_comparison_identity_admissible(
    frozen: Mapping[str, Any],
    live_plan: GyComparisonProjectionPlan,
) -> bool:
    """Accept only absent/current or exactly self-validating v1 trace custody."""

    manifest = frozen.get("comparison_admission_manifest")
    if manifest in (None, live_plan.manifest):
        return True
    if (
        frozen.get("comparison_projection_schema_version")
        != GY_COMPARISON_PROJECTION_LEGACY_SCHEMA_VERSION
        or frozen.get("comparison_rule_version") != GY_VERIFICATION_COMPARISON_LEGACY_RULE_VERSION
    ):
        return False
    try:
        legacy_plan = build_gy_comparison_projection_plan_from_manifest(
            frozen,
            manifest=manifest,
            owner_rule_registry=(canonical_promotion_verification_comparison_owner_rule_registry()),
        )
    except ValueError:
        return False
    return frozen.get("comparison_content_hash") == (
        _cycle_trace_comparison_content_hash(frozen, legacy_plan)
    )


def _cycle_trace_comparison_identity_issues(
    payload: Mapping[str, Any],
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    if (
        payload.get("comparison_projection_schema_version")
        != GY_COMPARISON_PROJECTION_SCHEMA_VERSION
    ):
        issues.append({"code": "comparison_projection_schema_version_invalid"})
    if payload.get("comparison_rule_version") != GY_VERIFICATION_COMPARISON_RULE_VERSION:
        issues.append({"code": "comparison_rule_version_invalid"})
    try:
        plan = _cycle_trace_plan_from_manifest(payload)
    except ValueError as exc:
        issues.append({"code": "comparison_admission_manifest_invalid", "error": str(exc)})
    else:
        if payload.get("comparison_content_hash") != _cycle_trace_comparison_content_hash(
            payload,
            plan,
        ):
            issues.append({"code": "comparison_content_hash_drift"})
    return issues


def _cycle_trace_plan_from_manifest(
    payload: Mapping[str, Any],
) -> GyComparisonProjectionPlan:
    return build_gy_comparison_projection_plan_from_manifest(
        payload,
        manifest=payload.get("comparison_admission_manifest"),
        owner_rule_registry=(canonical_promotion_verification_comparison_owner_rule_registry()),
    )


def _content_bound_canonical_json(payload: Mapping[str, Any]) -> str:
    """Serialize an artifact excluding only its explicitly allowed volatile metadata."""

    normalized = _mapping(payload)
    exclusion_values = frozenset(_list_of_strings(normalized.get("content_hash_excluded_fields")))
    allowed = frozenset().union(*_CONTENT_HASH_ALLOWED_EXCLUSIONS.values())
    return _canonical_json(
        {
            key: value
            for key, value in normalized.items()
            if key not in exclusion_values.intersection(allowed)
        }
    )


def _preserve_frozen_operational_metrics(bundle: dict[str, Any], root: Path) -> None:
    """Overlay shared operational leaves across the declared output denominator."""

    for relative_path, bundle_key, _hash_field, _mode in _ARTIFACT_WRITE_SPECS:
        path = root / relative_path
        if not path.is_file():
            continue
        frozen = _read_json(path)
        artifact = _mapping(bundle.get(bundle_key))
        reconciled = overlay_gy_shared_operational_leaves(frozen, artifact)
        if not isinstance(reconciled, dict):  # pragma: no cover - artifacts are mappings
            raise ValueError("gy_operational_reconciliation_mapping_required")
        bundle[bundle_key] = reconciled


def _recursive_values_for_key(value: Any, key: str) -> set[str]:
    values: set[str] = set()
    if isinstance(value, Mapping):
        for child_key, child_value in value.items():
            if child_key == key:
                values.update(_list_of_strings(child_value))
            values.update(_recursive_values_for_key(child_value, key))
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for item in value:
            values.update(_recursive_values_for_key(item, key))
    return values


def _normalized_log(value: Any, maximum: float) -> float:
    if maximum <= 0:
        return 0.0
    return math.log1p(float(value or 0)) / maximum


def _normalized_linear(value: Any, maximum: float) -> float:
    if maximum <= 0:
        return 0.0
    return float(value or 0) / maximum


def _identifier(value: str) -> str:
    normalized = "".join(char if char.isalnum() else "_" for char in value.lower())
    normalized = "_".join(part for part in normalized.split("_") if part)
    return normalized if normalized and normalized[0].isalpha() else f"candidate_{normalized}"


def _repo_relative(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _repo_relative_mounted_evidence_path(path: Path, root: Path) -> str:
    """Return lexical repo identity for read-only mounts without resolving targets."""

    lexical_root = root.absolute()
    lexical_path = path.absolute()
    try:
        return lexical_path.relative_to(lexical_root).as_posix()
    except ValueError as exc:
        raise SourceHashCheckoutPathError(
            f"owner evidence path is outside repo root: {path}"
        ) from exc


def _canonical_repo_relative_path(repo_root: Path, source_path: Path) -> str:
    """Return a resolved source path relative to its checkout root, or fail closed."""

    root = repo_root.resolve()
    try:
        return source_path.resolve().relative_to(root).as_posix()
    except ValueError as exc:
        raise SourceHashCheckoutPathError(
            f"source path is outside repo root: {source_path}"
        ) from exc


def _source_path_from_repo_relative(repo_root: Path, source_path: str) -> Path:
    """Resolve a recorded repo-relative source path while rejecting checkout paths."""

    raw_path = Path(source_path)
    if raw_path.is_absolute():
        raise SourceHashCheckoutPathError(
            f"source witness path must be repo-relative: {source_path}"
        )
    resolved = (repo_root.resolve() / raw_path).resolve()
    _canonical_repo_relative_path(repo_root, resolved)
    return resolved


def _render_report(report: Mapping[str, Any], output_format: str) -> None:
    if output_format == "json":
        print(
            json.dumps(
                _json_value(report),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
        )
        return
    print(f"status={report.get('status')}")
    for issue in _list_of_mappings(report.get("issues")):
        print(f"- {issue.get('code')}: {issue}")
    print(f"wall_time_seconds={report.get('wall_time_seconds')}")


def _semantic_report(
    report: Mapping[str, Any],
    *,
    mode: str,
) -> dict[str, Any]:
    """Normalize one CLI result without changing its documented process exit."""

    observed = dict(report)
    if mode == "corrupt-field-drift-check":
        semantic_issues = [
            issue
            for issue in _list_of_mappings(observed.get("issues"))
            if str(issue.get("code", "")).startswith("corrupt_field_drift_")
        ]
        semantic_status = str(observed.get("status") or "pass")
    else:
        semantic_status = str(observed.get("status") or "fail")
        semantic_issues = _list_of_mappings(observed.get("issues"))
    payload: dict[str, Any] = {
        **observed,
        "validator": VALIDATOR_ID,
        "mode": mode,
        "status": semantic_status,
        "issues": semantic_issues,
    }
    payload.pop("receipt_sha256", None)
    payload["receipt_sha256"] = (
        "sha256:"
        + hashlib.sha256(
            json.dumps(
                _json_value(payload),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()
    )
    return payload


def main(argv: list[str] | None = None) -> int:
    """Run the frozen checker, writer, mutation, or live owner audit."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--source-owner-root", type=Path)
    parser.add_argument("--workspace-root", type=Path)
    parser.add_argument("--expected-source-freeze", required=True)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--candidate-dir", type=Path)
    parser.add_argument("--measure-write-transition", action="store_true")
    parser.add_argument("--expected-transition-manifest", type=Path)
    parser.add_argument("--capture-stage1-n4", action="store_true")
    parser.add_argument("--accept-stage1-n4-journal", type=Path)
    parser.add_argument("--rederive-audit", action="store_true")
    parser.add_argument("--corrupt-field-drift-check", action="store_true")
    parser.add_argument("--output-format", choices=("text", "json"), default="text")
    args = parse_args_for_timing(
        parser,
        argv,
        mode_options=(
            "--accept-stage1-n4-journal",
            "--candidate-dir",
            "--capture-stage1-n4",
            "--check",
            "--corrupt-field-drift-check",
            "--measure-write-transition",
            "--rederive-audit",
            "--write",
        ),
    )
    capture_selected = sum(
        bool(value)
        for value in (
            args.capture_stage1_n4,
            args.accept_stage1_n4_journal is not None,
        )
    )
    candidate_mode = args.candidate_dir is not None
    if args.measure_write_transition:
        incompatible = any(
            (
                args.check,
                args.write,
                candidate_mode,
                args.rederive_audit,
                args.corrupt_field_drift_check,
            )
        )
        if incompatible or capture_selected > 1:
            parser.error("select exactly one action")
    elif candidate_mode:
        if any((args.check, args.write, args.rederive_audit, args.corrupt_field_drift_check)):
            parser.error("candidate output cannot be combined with a persisted/read action")
        if capture_selected > 1:
            parser.error("select only one N4 capture source")
        if args.expected_transition_manifest is not None:
            parser.error("candidate output does not accept a persisted transition manifest")
    else:
        selected = sum(
            bool(value)
            for value in (
                args.check,
                args.write,
                args.capture_stage1_n4,
                args.accept_stage1_n4_journal is not None,
                args.rederive_audit,
                args.corrupt_field_drift_check,
            )
        )
        if selected != 1:
            parser.error("select exactly one action")
    writer_selected = bool(
        not args.measure_write_transition
        and not candidate_mode
        and (args.write or args.capture_stage1_n4 or args.accept_stage1_n4_journal is not None)
    )
    if writer_selected != (args.expected_transition_manifest is not None):
        parser.error(
            "writer actions require --expected-transition-manifest; measurement forbids it"
        )
    root = args.repo_root.resolve()
    try:
        from tools.quality.validation.substrate_source_context import (
            candidate_source_context_for_entrypoint,
        )

        source_context = candidate_source_context_for_entrypoint(
            root,
            source_owner_root=args.source_owner_root,
            workspace_root=args.workspace_root,
        )
        if source_context is not None and args.write:
            parser.error("selected source writes require --candidate-dir")
        expected_manifest = (
            _read_json(args.expected_transition_manifest.resolve())
            if args.expected_transition_manifest is not None
            else None
        )
        if source_context is not None and not candidate_mode and writer_selected:
            parser.error("selected source writes require --candidate-dir")
        candidate_dir = args.candidate_dir
        if (
            source_context is not None
            and candidate_dir is not None
            and not candidate_dir.is_absolute()
        ):
            candidate_dir = source_context.workspace_root / candidate_dir
        if args.measure_write_transition:
            report = write(
                root,
                expected_source_freeze=args.expected_source_freeze,
                allow_live_n4_capture=args.capture_stage1_n4,
                n4_capture_journal=args.accept_stage1_n4_journal,
                persist=False,
                source_context=source_context,
            )
        elif candidate_mode:
            report = write(
                root,
                expected_source_freeze=args.expected_source_freeze,
                allow_live_n4_capture=args.capture_stage1_n4,
                n4_capture_journal=args.accept_stage1_n4_journal,
                persist=False,
                candidate_dir=candidate_dir,
                source_context=source_context,
            )
        elif args.accept_stage1_n4_journal is not None:
            report = write(
                root,
                expected_source_freeze=args.expected_source_freeze,
                n4_capture_journal=args.accept_stage1_n4_journal,
                expected_transition_manifest=expected_manifest,
                source_context=source_context,
            )
        elif args.capture_stage1_n4:
            report = write(
                root,
                expected_source_freeze=args.expected_source_freeze,
                allow_live_n4_capture=True,
                expected_transition_manifest=expected_manifest,
                source_context=source_context,
            )
        elif args.write:
            report = write(
                root,
                expected_source_freeze=args.expected_source_freeze,
                allow_live_n4_capture=args.capture_stage1_n4,
                n4_capture_journal=args.accept_stage1_n4_journal,
                expected_transition_manifest=expected_manifest,
                source_context=source_context,
            )
        elif args.candidate_dir is not None:
            report = write(
                root,
                expected_source_freeze=args.expected_source_freeze,
                persist=False,
                candidate_dir=args.candidate_dir,
                source_context=source_context,
            )
        elif args.rederive_audit:
            report = rederive_audit(
                root,
                expected_source_freeze=args.expected_source_freeze,
                source_context=source_context,
            )
        elif args.corrupt_field_drift_check:
            report = corrupt_field_drift_check(
                root,
                expected_source_freeze=args.expected_source_freeze,
                source_context=source_context,
            )
        else:
            report = validate(
                root,
                expected_source_freeze=args.expected_source_freeze,
                source_context=source_context,
            )
    except GapWitnessTargetMissingError as exc:
        report = {
            "status": "fail",
            "issues": [{"code": "gap_witness_target_missing", "error": str(exc)}],
        }
    except SourceHashCheckoutPathError as exc:
        report = {
            "status": "fail",
            "issues": [{"code": "source_hash_checkout_path_dependent", "error": str(exc)}],
        }
    except (OSError, OwnerDataUnavailableError, RuntimeError, ValueError) as exc:
        report = {
            "status": "fail",
            "issues": [{"code": "second_domain_pack_execution_failed", "error": str(exc)}],
        }
    try:
        dependency_result = read_foundry_dependency_discriminant(repo_root=root)
        dependency_projection = dependency_environment_diagnostic_projection(dependency_result)
    except Exception:
        dependency_projection = {
            "decision_role": "ambient_non_decisive",
            "content_ref": None,
            "discriminant_ref": None,
            "status": "not_established",
            "first_case": None,
        }
    report = {
        **report,
        "dependency_environment_diagnostic": dependency_projection,
    }
    if args.corrupt_field_drift_check:
        exit_code = 1 if report.get("status") == "fail" else 2
    else:
        exit_code = 0 if report.get("status") == "pass" else 1
    mode = next(
        name
        for name, selected in (
            ("check", args.check),
            ("write", args.write),
            ("candidate-dir", args.candidate_dir is not None),
            ("measure-write-transition", args.measure_write_transition),
            ("capture-stage1-n4", args.capture_stage1_n4),
            ("accept-stage1-n4-journal", args.accept_stage1_n4_journal is not None),
            ("rederive-audit", args.rederive_audit),
            ("corrupt-field-drift-check", args.corrupt_field_drift_check),
        )
        if selected
    )
    _render_report(
        _semantic_report(report, mode=mode),
        args.output_format,
    )
    return exit_code


if __name__ == "__main__":
    import sys

    raise SystemExit(
        run_timed_entrypoint(
            main,
            script_path=__file__,
            argv=sys.argv[1:],
            started_perf_counter=_TIMING_STARTED_AT,
        )
    )
