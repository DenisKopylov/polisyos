"""Real N4 source/profile preparation and served N5 replay helpers for tests."""

from __future__ import annotations

import copy
import dataclasses
import json
import math
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import pytest

from polisyos.common.serialization import extract_llm_json_object
from polisyos.core.security.tenant_context import tenant_scope
from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality.substrate_registry import (
    CatalogServingSourcePaths,
    CatalogServingSourceSelection,
)
from tests._helpers.controlled_candidate_profile import (
    _SYNTHETIC_SCOPE_REVIEW_ID,
    ControlledSKGSourceSelection,
    _configured_procurement_profile,
    _controlled_direct_ncm_outcome_state_paths,
    _controlled_formalizer_action_indices,
    _controlled_procurement_recording,
    _current_compiler_problem,
    _declare_controlled_draft,
    _materialize_controlled_world_model_build,
    _materialize_controlled_world_model_record,
    _source_role_shape_pair,
    _validate_controlled_skg_source,
    synthetic_controlled_candidate_provider_profile,
)
from tests._helpers.controlled_candidate_profile import (
    _seed_controlled_selected_skg_source as _build_candidate_only_skg_source,
)
from tools.quality.validation import (
    check_layer3_gy_design_generation_contract as n4_contract,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _candidate_source_l3_row_counts(path: Path) -> dict[str, int]:
    """Read bounded row counts from the selected controlled L3 fixture."""
    import duckdb

    connection = duckdb.connect(str(path), read_only=True)
    try:
        return {
            "lex_amendments": int(
                connection.execute("SELECT COUNT(*) FROM lex_amendments").fetchone()[0]
            ),
            "lex_normative_ready_facts": int(
                connection.execute("SELECT COUNT(*) FROM lex_normative_ready_facts").fetchone()[0]
            ),
            "lex_reference_edges": int(
                connection.execute("SELECT COUNT(*) FROM lex_reference_edges").fetchone()[0]
            ),
            "lex_rule_thresholds": int(
                connection.execute("SELECT COUNT(*) FROM lex_rule_thresholds").fetchone()[0]
            ),
        }
    finally:
        connection.close()


_RECORDING_ID = "gy_n4_cgf_decisive_capture_1_20260704_092222_049411"
_ORIGINAL_SECOND_CAPTURE_RECORDING_ID = "gy_n4_replay_20260704_095710_425807_7bf5552df372"
_SERVED_WDI_N7_CANDIDATE_ONLY_SOURCE = (
    "Proposals remain candidate-only until independent evidence supports any measured effect."
)
_ORIGINAL_SECOND_CAPTURE_CONTENT_HASH = (
    "sha256:107f896fb1fd1c37170b74c88726c07169277d05d3ec5459ceb360919e692cb1"
)
_DURATION_PRESERVING_SECOND_CAPTURE_CONTENT_HASH = (
    "sha256:52d7dbf2af40078ba2f715ae49f05b864f37f3e41e5d15e16963ba4b41eacf29"
)
_SYNTHETIC_N5_SCOPE_DISCLOSURE = (
    "This is a synthetic capacity experiment using three fixture-only selectors, "
    "synthetic_fixture_entity_1, synthetic_fixture_entity_2, and "
    "synthetic_fixture_entity_3, in intervention order; "
    "their correspondence to the historical populations is not established. "
    "The output is candidate-only and does not demonstrate the original policy scope."
)
_FISCAL_TAX_SCOPE_SOURCE = (
    "For Ukraine (UKR) in 2024, using 2024 data as of 2024-12-31, assess a fiscal "
    "candidate that explicitly sets global.tax_rate to the declared rate, rather than "
    "multiplying a monetary balance. Maximize the hypothetical government.balance "
    "outcome, measured in USD, for Ukrainian fiscal analysts."
)
_FISCAL_TAX_CANDIDATE_SOURCE = (
    "All proposals remain candidate-only until independent evidence supports any measured effect."
)
_FISCAL_PRIOR_BALANCE_CANDIDATE_SOURCE = (
    "For candidate input, use the prior observed economic.fiscal_balance for Ukraine's general "
    "government in 2023 as annual observation time, measured in USD per country for each "
    "calendar year. Keep this candidate-only and separate from the modeled government.balance "
    "outcome."
)


def _matches_registered_candidate_request(raw_request: object, registered_request: str) -> bool:
    """Accept only the exact request emitted by one registered fixture builder."""
    return type(raw_request) is str and raw_request == registered_request


def _candidate_only_constraint_source_text(problem: Any) -> str:
    """Return the exact preserved candidate-only constraint from one problem."""
    constraints = tuple(
        item for item in problem.constraints if item.constraint_id == "no_authority_without_a"
    )
    if len(constraints) != 1 or not isinstance(constraints[0].source_text, str):
        raise ValueError("controlled_n4_candidate_only_constraint_not_unique")
    return constraints[0].source_text


def _controlled_overlay_candidate_only_raw_request(
    recording_id: str = _RECORDING_ID,
) -> str:
    """Extend the selected overlay source with explicit joint-candidate terms."""
    matches = tuple(
        item
        for item in n4_contract._load_recordings(REPO_ROOT)
        if item.get("design_problem_id") == recording_id
    )
    if len(matches) != 1:
        raise ValueError("controlled_n4_overlay_source_recording_not_unique")
    problem = _current_compiler_problem(matches[0])
    source_text = _candidate_only_constraint_source_text(problem)
    return (
        f"{problem.nl_provenance.raw_request} The candidate simulation evaluates "
        "tax_relief_rate and procurement_shock_intensity together with "
        "budget_allocation_multiplier as one joint candidate. This candidate-only "
        "simulation does not establish policy authority, adoption, verified coupling, "
        f"an effect, or child-to-parent refinement. {source_text}"
    )


def _original_second_capture_candidate_only_raw_request() -> str:
    """Preserve the original capture prefix while declaring its candidate observation."""
    matches = tuple(
        item
        for item in n4_contract._load_recordings(REPO_ROOT)
        if item.get("recording_id") == _ORIGINAL_SECOND_CAPTURE_RECORDING_ID
    )
    if len(matches) != 1 or matches[0].get("recording_content_hash") != (
        _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH
    ):
        raise ValueError("original_second_capture_request_source_identity_mismatch")
    problem = _current_compiler_problem(matches[0])
    source_text = _candidate_only_constraint_source_text(problem)
    return (
        f"{problem.nl_provenance.raw_request} For candidate-only evaluation, use "
        "economic.gdp for Ukraine's national economy from 2024-01-01 through 2026-12-31, "
        "with annual observation time by calendar year, measured in USD per country. "
        f"{source_text}"
    )


_CANDIDATE_SCM_OVERRIDE_FIELDS = frozenset(
    {
        "target_baseline",
        "outcome_baseline",
        "outcome_per_target_unit",
        "outcome_noise_stddev",
    }
)


def _require_catalog_selection_source_path(
    selection: CatalogServingSourceSelection,
    source: CatalogServingSourcePaths | None,
) -> None:
    """Bind a preselected Catalog object to its exact configured database path."""

    if type(selection) is not CatalogServingSourceSelection:
        raise TypeError("controlled_n4_external_catalog_selection_untyped")
    if type(source) is not CatalogServingSourcePaths:
        raise TypeError("controlled_n4_external_catalog_source_untyped")
    try:
        snapshot_root = selection.snapshot_root.resolve(strict=True)
        expected_database = (snapshot_root / selection.database_relative_path).resolve(strict=True)
        expected_owner_root = (
            selection.source_owner_root.resolve(strict=True)
            if selection.source_owner_root is not None
            else None
        )
    except (OSError, RuntimeError) as exc:
        raise ValueError("controlled_n4_external_catalog_path_unavailable") from exc
    if (
        expected_database != snapshot_root / selection.database_relative_path
        or source.snapshot_root != snapshot_root
        or source.database_path != expected_database
        or source.database_relative_path != selection.database_relative_path
        or source.catalog_run_profile != selection.catalog_run_profile
        or source.source_owner_root != expected_owner_root
        or source.selection_basis != "explicit_path_candidate_only"
    ):
        raise ValueError("controlled_n4_external_catalog_selection_path_mismatch")


def _validated_candidate_scm_overrides(
    overrides: object,
) -> dict[str, float]:
    """Validate finite candidate-model parameters before fixture side effects."""
    if type(overrides) is not dict:
        raise TypeError("controlled_candidate_scm_overrides_untyped")
    unknown = set(overrides) - _CANDIDATE_SCM_OVERRIDE_FIELDS
    if unknown:
        raise ValueError("controlled_candidate_scm_override_field_unsupported")
    if any(type(value) is not float or not math.isfinite(value) for value in overrides.values()):
        raise ValueError("controlled_candidate_scm_override_not_finite_float")
    return dict(overrides)


def _validated_candidate_scm_overrides_by_child(
    overrides: object,
    *,
    child_count: int,
) -> dict[int, dict[str, float]]:
    """Validate the exact N4 child indices and typed candidate-model override rows."""
    if overrides is None:
        return {}
    if type(overrides) is not dict:
        raise TypeError("controlled_candidate_scm_child_overrides_untyped")
    result: dict[int, dict[str, float]] = {}
    for index, fields in overrides.items():
        if type(index) is not int or index < 0 or index >= child_count:
            raise ValueError("controlled_candidate_scm_child_index_out_of_range")
        result[index] = _validated_candidate_scm_overrides(fields)
    return result


def _selected_child_n5_baseline(
    baseline_state: Mapping[str, float],
    *,
    target_world_slot: str,
    outcome_variable: str,
    overrides: Mapping[str, float],
) -> dict[str, float]:
    """Build one synthetic child baseline from its declared target and outcome."""
    selected_variables = {target_world_slot, outcome_variable}
    selected = {
        name: float(value) for name, value in baseline_state.items() if name in selected_variables
    }
    selected.setdefault(target_world_slot, 0.0)
    selected.setdefault(outcome_variable, 0.0)
    if "target_baseline" in overrides:
        selected[target_world_slot] = overrides["target_baseline"]
    if "outcome_baseline" in overrides:
        selected[outcome_variable] = overrides["outcome_baseline"]
    return selected


def _ncm_declared_variables(ncm_spec: Any) -> set[str]:
    """Match NCMQueryData's model-variable set for this selected test NCM."""
    known = set(ncm_spec.endogenous_vars)
    if ncm_spec.scm_spec is not None:
        known.update(ncm_spec.scm_spec.graph.nodes)
    if not known:
        for equation in ncm_spec.structural_equations:
            known.add(equation.variable)
            known.update(equation.parents)
    if not known:
        raise ValueError("controlled_n4_selected_ncm_declared_variables_missing")
    return known


def _require_child_ncm_scope(
    ncm_spec: Any,
    *,
    target_world_slot: str,
    outcome_variable: str,
) -> None:
    """Refuse fixture drift beyond this declaration's exact two-node NCM."""
    if _ncm_declared_variables(ncm_spec) != {target_world_slot, outcome_variable}:
        raise ValueError("controlled_n4_selected_ncm_model_scope_unexpected")


def _source_recorded_n4_retry_inputs(recording: dict[str, Any]) -> dict[str, int]:
    """Read the retry settings needed to align the recorded N4 response window."""
    capture_summary = recording.get("capture_summary")
    if not isinstance(capture_summary, dict):
        raise ValueError("controlled_n4_recorded_runtime_config_missing")
    runtime_config = capture_summary.get("effective_runtime_config")
    if not isinstance(runtime_config, dict):
        raise ValueError("controlled_n4_recorded_runtime_config_missing")
    fields = {
        "POLISYOS_DRAFTER_PASS_RETRY_COUNT": "drafter_pass_retry_count",
        "POLISYOS_FORMALIZER_LLM_RETRIES": "formalizer_retry_count",
    }
    values: dict[str, int] = {}
    for environment_name, field_name in fields.items():
        value = runtime_config.get(field_name)
        if type(value) is not int or value < 0:
            raise ValueError("controlled_n4_recorded_runtime_config_invalid:" + field_name)
        values[environment_name] = value
    return values


def _bind_source_recorded_n4_retry_inputs(
    recording: dict[str, Any], monkeypatch: Any
) -> dict[str, int]:
    """Use capture-bound retry counts rather than ambient replay defaults."""
    values = _source_recorded_n4_retry_inputs(recording)
    for environment_name, value in values.items():
        monkeypatch.setenv(environment_name, str(value))
    return values


@dataclass(frozen=True)
class PreparedGenericN4ServedReplay:
    """Controlled source and complete N4-derived profile set for a serving app."""

    tmp_path: Path
    cas_root: Path
    runtime_api_context: Any
    app_kwargs: dict[str, Any]
    request_json: dict[str, Any]
    recording: dict[str, Any]
    source_recording_id: str
    source_recording_content_hash: str
    recorded_problem: Any
    organ_run: Any
    selected_reference: Any
    selected_source_ref: Any
    selected_source_profile: Any
    selected_skg_db_path: Path
    selected_skg_version_id: int
    selected_skg_snapshot_ref: str
    selected_skg_source: ControlledSKGSourceSelection
    selected_skg_source_checkpoints: tuple[str, ...]
    base_profile: Any
    base_declaration: Any
    generic_profiles: tuple[Any, ...]
    generic_child_profiles: tuple[Any, ...]
    children: tuple[Any, ...]
    child_keys: tuple[str, ...]
    root_profile: Any
    model_id: str
    tenant_id: str
    cell_id: str
    source_root: Path | None = None
    source_root_witness: dict[str, Any] = dataclasses.field(default_factory=dict)

    def track_provider_receipts(self) -> Callable[[], tuple[Path, ...]]:
        """Select only exchanges after this cut in an isolated serving directory."""
        root = self.tmp_path / "synthetic-stage-exchanges"
        previous = {path: path.read_bytes() for path in root.glob("*/receipt.json")}
        if not previous:
            raise AssertionError("n4_preparation_receipts_missing")

        def new_receipts() -> tuple[Path, ...]:
            if any(path.read_bytes() != saved for path, saved in previous.items()):
                raise AssertionError("n4_preparation_receipt_changed")
            return tuple(sorted(set(root.glob("*/receipt.json")) - previous.keys()))

        return new_receipts


@dataclass(frozen=True)
class PreparedGenericN4GroundingProbe:
    """A source-bound N4 result stopped before child profile preparation."""

    recording: dict[str, Any]
    source_recording_id: str
    source_recording_content_hash: str
    recorded_problem: Any
    result: Any
    selected_skg_source: ControlledSKGSourceSelection
    source_root: Path | None = None
    source_root_witness: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclass(frozen=True)
class N4ServedRunReceipt:
    """Observed output from the actual control worker and fresh run-details GET."""

    accepted_payload: dict[str, Any]
    job_id: str
    job_state: str
    control_run_id: str
    run_id: str
    failure_code: str
    failure_message: str
    get_payload: dict[str, Any]
    projection: dict[str, Any]
    successful_observation: dict[str, Any]
    n5_result_ref: Any
    checkpoint: dict[str, Any]
    actual_sibling_failure: dict[str, Any]
    child_attempt_profile_ids: tuple[str, ...]
    completed_child_profile_ids: tuple[str, ...]
    failed_child_profile_ids: tuple[str, ...]
    successful_child_runs: tuple[Any, ...]
    corrupt_projection: dict[str, Any] | None
    incomplete_profile_projection: dict[str, Any] | None
    missing_result_ref_error_code: str


@dataclass(frozen=True)
class N4BudgetStopRunReceipt:
    """Observed actual N6 budget stop and its HTTP checkpoint projection."""

    accepted_payload: dict[str, Any]
    job_id: str
    job_state: str
    control_run_id: str
    run_id: str
    get_payload: dict[str, Any]
    job_status_payload: dict[str, Any]
    projection: dict[str, Any]
    checkpoint: dict[str, Any]
    child_node_refs: tuple[str, ...]


def _safe_n5_diagnostic_code(value: object) -> str | None:
    """Keep diagnostic output to bounded lower-case machine codes only."""
    if value is None:
        return None
    if type(value) is not str or not 1 <= len(value) <= 96:
        return "unclassified"
    if not ("a" <= value[0] <= "z") or any(
        not ("a" <= char <= "z" or "0" <= char <= "9" or char == "_") for char in value
    ):
        return "unclassified"
    return value


def _selected_generic_n4_request_json(
    *,
    service: Any,
    prepared: PreparedGenericN4ServedReplay,
    controlled_candidate_gateway: Any,
    expected_partial_child_stages: int | None = None,
    partial_sibling_failure_check: Callable[[], bool] | None = None,
    partial_budget_check: Callable[[Any], bool] | None = None,
    expect_first_child_revision: bool = False,
) -> dict[str, Any]:
    """Select the exact controlled local model profile for one served N4 request."""
    from polisyos.runtime.http.services.control.nl_fixture_bridge import LocalNLFixtureIssuer
    from tests._helpers.control_worker import stop_embedded_control_worker
    from tests._helpers.local_nl_fixture import install_local_nl_fixture

    candidate_intent = (
        "n4_unique_parent_source_members.v1" if len(prepared.generic_child_profiles) > 1 else None
    )
    question = prepared.request_json["request"]
    questions = (question,)
    profile_hashes = tuple(profile.content_hash for profile in prepared.generic_profiles)
    stop_embedded_control_worker(service)
    issuer = getattr(service, "_local_nl_fixture", None)
    if issuer is None:
        profile_id = install_local_nl_fixture(
            service,
            controlled_candidate_gateway,
            prepared.tmp_path,
            model_id=prepared.model_id,
            questions=questions,
            simulation_profiles=prepared.generic_profiles,
            simulation_candidate_intent=candidate_intent,
            expected_partial_child_stages=expected_partial_child_stages,
            partial_sibling_failure_check=partial_sibling_failure_check,
            partial_budget_check=partial_budget_check,
            expect_first_child_revision=expect_first_child_revision,
        )
    else:
        if (
            type(issuer) is not LocalNLFixtureIssuer
            or issuer.profile_id != "nl_local_fixture"
            or issuer.model_id != prepared.model_id
            or issuer.endpoint != controlled_candidate_gateway.base_url
            or issuer.questions != questions
            or issuer.simulation_profile_hashes != profile_hashes
            or issuer.simulation_candidate_intent != candidate_intent
            or expected_partial_child_stages is not None
            or partial_sibling_failure_check is not None
            or partial_budget_check is not None
            or expect_first_child_revision
        ):
            raise AssertionError("n4_controlled_local_profile_scope_mismatch")
        profile_id = issuer.profile_id
    selected = {**prepared.request_json, "llm_profile_ids": [profile_id]}
    if candidate_intent is not None:
        selected["joint_interaction_candidate_intent"] = candidate_intent
    return selected


def _emit_served_phase(
    phase_callback: Any | None,
    stage: str,
    *,
    job_id: str | None = None,
    run_id: str | None = None,
) -> None:
    """Emit one optional test-only lifecycle marker without recording payloads."""
    if phase_callback is not None:
        phase_callback(stage, job_id, run_id)


def _contract_value_matches(observed: Any, expected: Any) -> bool:
    """Compare a decoded fixture value with its typed JSON sequence shape."""
    if isinstance(expected, list):
        return (
            isinstance(observed, (list, tuple))
            and len(observed) == len(expected)
            and all(
                _contract_value_matches(actual, item)
                for actual, item in zip(observed, expected, strict=True)
            )
        )
    if isinstance(expected, dict):
        return (
            isinstance(observed, dict)
            and set(observed) == set(expected)
            and all(_contract_value_matches(observed[key], item) for key, item in expected.items())
        )
    return type(observed) is type(expected) and observed == expected


def _original_second_capture_expected_output(
    *,
    recording_id: str,
    recording_content_hash: str,
) -> dict[str, Any]:
    """Return expectations only for the exact immutable source recording."""
    if (recording_id, recording_content_hash) != (
        _ORIGINAL_SECOND_CAPTURE_RECORDING_ID,
        _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH,
    ):
        raise RuntimeError("original_second_capture_expected_source_mismatch")
    candidate_groups_by_proposal = {
        "gy_n4.industrial_retention_tax_credit": (
            "tax_relief_rate",
            ("global.tax_rate",),
        ),
        "gy_n4.procurement_distress_backstop": (
            "procurement_shock_intensity",
            ("cells.distress_score",),
        ),
    }
    return {
        "candidate_groups_by_proposal": candidate_groups_by_proposal,
        "dispositions": {
            **dict.fromkeys(candidate_groups_by_proposal, "shadow_bound"),
            "gy_n4.msme_working_capital_guarantee": "unknown_blocked",
        },
        "diversity_report": {
            "min_required": 3,
            "candidate_count": 3,
            "unique_diversity_key_count": 3,
            "diverse_enough": True,
        },
        "grounding_disposition_summary": {
            "total_candidates": 3,
            "shadow_bound": 2,
            "abstain_or_blocked": 1,
        },
    }


def _original_second_capture_candidate_semantics(
    result: Any,
) -> dict[str, tuple[str, str, tuple[str, ...]]]:
    """Project typed producer candidates to their complete semantic identity tuple."""
    observed: dict[str, tuple[str, str, tuple[str, ...]]] = {}
    for candidate in result.candidates:
        candidate_id = str(candidate.candidate_id)
        atom = candidate.atom
        operator_kind = atom.operator_kind.trinity_kind
        if hasattr(operator_kind, "value"):
            operator_kind = operator_kind.value
        targets = tuple(str(target) for target in atom.target_world_slots)
        if candidate_id in observed or not targets:
            raise AssertionError("original_second_capture_candidate_identity_not_unique")
        observed[candidate_id] = (str(atom.content_hash), str(operator_kind), targets)
    return observed


def _grounding_disposition_diagnostic(
    result: Any,
) -> tuple[tuple[str, str, str, str | None, str | None, dict[str, Any] | None], ...]:
    """Keep exact fixture refusals visible without dumping generated payloads."""
    return tuple(
        (
            row.proposal_id,
            str(row.disposition),
            row.selected_relation,
            row.cg2_reason,
            row.cg3_reason,
            row.rejected_cause,
        )
        for row in result.grounding_dispositions
    )


def _assert_original_second_capture_empty_input_result(
    result: Any,
    *,
    design_problem_ref: str,
) -> None:
    """Prove that an identity-only SKG and empty L6 owner produce no bound candidates."""
    expected_diversity = {
        "min_required": 3,
        "candidate_count": 3,
        "unique_diversity_key_count": 3,
        "diverse_enough": True,
    }
    if result.design_problem_ref != design_problem_ref or result.status != "generated":
        raise AssertionError("original_second_capture_empty_input_generation_identity_mismatch")
    for field, expected in expected_diversity.items():
        if not _contract_value_matches(getattr(result.diversity_report, field), expected):
            raise AssertionError("original_second_capture_empty_input_diversity_mismatch")
    summary = result.grounding_disposition_summary
    observed_summary = {
        "total_candidates": summary.total_candidates,
        "shadow_bound": summary.shadow_bound,
        "abstain_or_blocked": summary.abstain_or_blocked,
    }
    if observed_summary != {
        "total_candidates": 3,
        "shadow_bound": 0,
        "abstain_or_blocked": 3,
    }:
        raise AssertionError(
            "original_second_capture_empty_input_summary_mismatch:"
            f"observed={observed_summary!r};"
            f"dispositions={_grounding_disposition_diagnostic(result)!r}"
        )
    expected_dispositions = {
        "gy_n4.industrial_retention_tax_credit": "unknown_blocked",
        "gy_n4.procurement_distress_backstop": "unknown_blocked",
        "gy_n4.msme_working_capital_guarantee": "unknown_blocked",
    }
    observed_dispositions = {
        str(row.proposal_id): str(getattr(row.disposition, "value", row.disposition))
        for row in result.grounding_dispositions
    }
    if observed_dispositions != expected_dispositions or result.candidates:
        raise AssertionError(
            "original_second_capture_empty_input_disposition_mismatch:"
            f"observed={observed_dispositions!r};"
            f"candidates={len(result.candidates)};"
            f"diagnostics={_grounding_disposition_diagnostic(result)!r}"
        )
    if any(
        row.selected_relation != "unknown" or row.cg2_reason != "relation_not_bind_eligible"
        for row in result.grounding_dispositions
    ):
        raise AssertionError("original_second_capture_empty_input_refusal_reason_changed")


def _assert_original_second_capture_generation_result(
    result: Any,
    *,
    design_problem_ref: str,
    recording_id: str,
    recording_content_hash: str,
) -> dict[str, tuple[str, str, tuple[str, ...]]]:
    """Check the current parent binding and complete recorded N4 semantics."""
    expected = _original_second_capture_expected_output(
        recording_id=recording_id,
        recording_content_hash=recording_content_hash,
    )
    if result.design_problem_ref != design_problem_ref:
        raise AssertionError("original_second_capture_result_problem_ref_mismatch")
    if result.status != "generated":
        raise AssertionError("original_second_capture_generation_not_generated")

    report = result.diversity_report
    for field, value in expected["diversity_report"].items():
        if not _contract_value_matches(getattr(report, field), value):
            raise AssertionError("original_second_capture_diversity_contract_mismatch")
    summary = result.grounding_disposition_summary
    for field, value in expected["grounding_disposition_summary"].items():
        observed = getattr(summary, field)
        if not _contract_value_matches(observed, value):
            raise AssertionError(
                "original_second_capture_summary_contract_mismatch:"
                f"field={field};expected={value!r};observed={observed!r};"
                f"dispositions={_grounding_disposition_diagnostic(result)!r}"
            )

    observed_dispositions: dict[str, str] = {}
    disposition_candidate_ids_by_proposal: dict[str, str] = {}
    for row in result.grounding_dispositions:
        proposal_id = str(row.proposal_id)
        if proposal_id in observed_dispositions:
            raise AssertionError("original_second_capture_duplicate_disposition")
        disposition = getattr(row.disposition, "value", row.disposition)
        observed_dispositions[proposal_id] = str(disposition)
        if disposition == "shadow_bound":
            candidate_id = getattr(row, "candidate_id", None)
            if (
                not isinstance(candidate_id, str)
                or candidate_id in disposition_candidate_ids_by_proposal.values()
            ):
                raise AssertionError("original_second_capture_shadow_candidate_binding_invalid")
            disposition_candidate_ids_by_proposal[proposal_id] = candidate_id
    if observed_dispositions != expected["dispositions"]:
        raise AssertionError("original_second_capture_complete_disposition_map_mismatch")

    observed_candidates = _original_second_capture_candidate_semantics(result)
    candidate_groups_by_id = {
        candidate_id: (operator_kind, tuple(sorted(targets)))
        for candidate_id, (
            _atom_ref,
            operator_kind,
            targets,
        ) in observed_candidates.items()
    }
    observed_groups_by_proposal: dict[str, tuple[str, tuple[str, ...]]] = {}
    for proposal_id, candidate_id in disposition_candidate_ids_by_proposal.items():
        group = candidate_groups_by_id.get(candidate_id)
        if group is None:
            raise AssertionError("original_second_capture_disposition_candidate_not_generated")
        observed_groups_by_proposal[proposal_id] = group
    if (
        len(observed_candidates) != 2
        or len(set(candidate_groups_by_id.values())) != len(observed_candidates)
        or observed_groups_by_proposal != expected["candidate_groups_by_proposal"]
    ):
        raise AssertionError("original_second_capture_candidate_semantics_mismatch")
    return observed_candidates


def _original_second_capture_child_group(child: Any) -> tuple[tuple[str, str], ...]:
    """Return the complete operator/target group represented by one typed child."""
    levers = tuple(child.problem.candidate_lever_space.candidate_levers)
    if not levers:
        raise AssertionError("original_second_capture_child_has_no_candidate_levers")
    return tuple(sorted((str(lever.operator_kind), str(lever.target_slot)) for lever in levers))


def _assert_original_second_capture_child_semantic_join(
    children: Any,
    candidate_semantics: dict[str, tuple[str, str, tuple[str, ...]]],
) -> dict[tuple[tuple[str, str], ...], tuple[str, ...]]:
    """Bind every contract candidate atom to exactly its derived typed child group."""
    expected: dict[tuple[tuple[str, str], ...], set[str]] = {}
    for atom_ref, operator_kind, targets in candidate_semantics.values():
        group = tuple(sorted((operator_kind, target) for target in targets))
        expected.setdefault(group, set()).add(atom_ref)
    observed: dict[tuple[tuple[str, str], ...], tuple[str, ...]] = {}
    for child in children:
        group = _original_second_capture_child_group(child)
        refs = tuple(sorted(str(ref) for ref in child.source_atom_refs))
        if not refs or len(refs) != len(set(refs)) or group in observed:
            raise AssertionError("original_second_capture_child_atom_group_not_unique")
        observed[group] = refs
    expected_normalized = {group: tuple(sorted(refs)) for group, refs in expected.items()}
    if observed != expected_normalized:
        raise AssertionError("original_second_capture_candidate_to_child_join_mismatch")
    return observed


def _hashed_model(model_type: type[Any], fields: dict[str, Any], *, hash_fn: Any):
    draft = model_type.model_construct(
        **fields,
        content_hash="sha256:" + "0" * 64,
    )
    body = draft.model_dump(mode="json", exclude={"content_hash"})
    return model_type.model_validate({**body, "content_hash": hash_fn(body)})


def _declare_selected_child_scopes(
    interventions: list[dict[str, Any]],
    *,
    tax_scope: tuple[str, str] = ("workers", "rural"),
    procurement_scope: tuple[str, str] = ("workers", "municipal"),
) -> None:
    """Add explicit declarations to the tax and procurement fixture rows only."""
    scopes = {
        "tax_relief_rate": (*tax_scope, "sequential"),
        "procurement_shock_intensity": (*procurement_scope, "bounds_only"),
    }
    scoped_rows = [row for row in interventions if row.get("kind") in scopes]
    if len(scoped_rows) != len(scopes) or {row["kind"] for row in scoped_rows} != set(scopes):
        raise AssertionError("controlled_recording_child_interventions_changed")
    for row in scoped_rows:
        population, region, identification_mode = scopes[row["kind"]]
        row.update(
            target_population_type=population,
            target_region_ids=[region],
            identification_mode=identification_mode,
            schedule={**row["schedule"], "duration_steps": 12},
        )


def _recording_response_payload(
    responses: object,
    response_index: int,
    *,
    expected_role: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read one hash-bound successful recorded stage through the canonical parser."""
    if not isinstance(responses, list) or not 0 <= response_index < len(responses):
        raise ValueError("controlled_recording_response_index_unresolved")
    response = responses[response_index]
    if (
        not isinstance(response, dict)
        or response.get("role") != expected_role
        or response.get("status") != "success"
    ):
        raise ValueError("controlled_recording_response_role_or_status_mismatch:" + expected_role)
    raw = response.get("raw_response")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("controlled_recording_response_bytes_missing:" + expected_role)
    if response.get("raw_response_hash") != gy_content_hash(raw):
        raise ValueError("controlled_recording_response_hash_mismatch:" + expected_role)
    return response, dict(extract_llm_json_object(raw))


def _select_synthetic_provider_stage_indices(
    source_recording: dict[str, Any],
    controlled_recording: dict[str, Any],
    *,
    expected_formalizer_kind: str,
) -> tuple[int, int, tuple[int, ...], int]:
    """Select aligned candidate stages by role, parsed shape, and order."""
    draft_index, _, _ = _source_role_shape_pair(
        source_recording,
        controlled_recording,
        role="draft",
        payload_key="interventions",
        payload_type=list,
    )
    multipass_index, _, _ = _source_role_shape_pair(
        source_recording,
        controlled_recording,
        role="drafter_multipass",
        payload_key="findings",
        payload_type=list,
    )
    critic_index, _, _ = _source_role_shape_pair(
        source_recording,
        controlled_recording,
        role="critic",
        payload_key="issues",
        payload_type=list,
    )
    source_formalizer_indices = _controlled_formalizer_action_indices(
        source_recording.get("responses"),
        expected_kind=expected_formalizer_kind,
    )
    controlled_formalizer_indices = _controlled_formalizer_action_indices(
        controlled_recording.get("responses"),
        expected_kind=expected_formalizer_kind,
    )
    if source_formalizer_indices != controlled_formalizer_indices:
        raise ValueError("synthetic_provider_formalizer_stage_alignment_mismatch")
    if not (
        draft_index
        < multipass_index
        < source_formalizer_indices[0]
        <= source_formalizer_indices[-1]
        < critic_index
    ):
        raise ValueError("synthetic_provider_stage_order_not_established")
    return (
        draft_index,
        multipass_index,
        source_formalizer_indices,
        critic_index,
    )


def _two_child_recording(
    recording: dict[str, Any], *, outcome_variable: str, declared_component_scopes: bool = False
) -> dict[str, Any]:
    """Derive a two-child controlled recording without claiming historical bytes."""
    from polisyos.pdc import gy_content_hash

    # This composite fixture has one persisted parent: the recorded input. The
    # controlled overlay below is an in-memory transformation step, not a
    # separately recorded artifact.
    source_recording_id = str(recording["recording_id"])
    source_recording_content_hash = str(recording["recording_content_hash"])
    controlled = _controlled_procurement_recording(
        recording,
        outcome_variable=outcome_variable,
    )
    responses = controlled["responses"]
    if not isinstance(responses, list):
        raise AssertionError("controlled_recording_responses_not_list")
    for response_index in _controlled_formalizer_action_indices(
        responses, expected_kind="procurement_shock_intensity"
    ):
        _response, payload = _recording_response_payload(
            responses, response_index, expected_role="formalizer"
        )
        interventions = payload["policy_spec"]["interventions"]
        retained = [row for row in interventions if row.get("kind") != "credit_guarantee"]
        if [row.get("kind") for row in retained] != [
            "tax_relief_rate",
            "procurement_shock_intensity",
        ]:
            raise AssertionError("controlled_recording_child_interventions_changed")
        if declared_component_scopes:
            _declare_selected_child_scopes(retained)
            for row in retained:
                if row["kind"] == "procurement_shock_intensity":
                    row["params"] = {**row["params"], "budget": 10}
        removed_ids = {row.get("intervention_id") for row in interventions if row not in retained}
        payload["policy_spec"]["interventions"] = retained
        payload["policy_spec"]["parameters"] = [
            row
            for row in payload["policy_spec"].get("parameters", [])
            if row.get("intervention_id") not in removed_ids
        ]
        _replace_recording_response_payload(
            controlled, response_index=response_index, payload=payload
        )

    draft_response_index, _, _ = _source_role_shape_pair(
        recording,
        controlled,
        role="draft",
        payload_key="interventions",
        payload_type=list,
    )
    _draft_response, draft_payload = _recording_response_payload(
        responses, draft_response_index, expected_role="draft"
    )
    draft_interventions = draft_payload.get("interventions")
    if not isinstance(draft_interventions, list) or len(draft_interventions) != 3:
        raise AssertionError("controlled_recording_draft_interventions_missing")
    retained_draft = [
        row
        for row in draft_interventions
        if isinstance(row, dict)
        and row.get("mechanism_type") in {"tax_relief_rate", "procurement_shock_intensity"}
    ]
    if [row.get("mechanism_type") for row in retained_draft] != [
        "tax_relief_rate",
        "procurement_shock_intensity",
    ]:
        raise AssertionError("controlled_recording_two_child_draft_actions_changed")
    draft_payload["interventions"] = retained_draft
    _replace_recording_response_payload(
        controlled, response_index=draft_response_index, payload=draft_payload
    )

    fixture_id = (
        "synthetic_two_n4_children_"
        + gy_content_hash(
            {
                "base_recording_id": source_recording_id,
                "base_content_hash": source_recording_content_hash,
                "response_hashes": [
                    row.get("raw_response_hash") for row in responses if isinstance(row, dict)
                ],
            }
        ).removeprefix("sha256:")[:20]
    )
    controlled["recording_id"] = fixture_id
    controlled["fixture_id"] = fixture_id
    controlled["recording_source"] = "synthetic_two_child_overlay_of_recorded_capture"
    controlled["derived_from_recording_id"] = source_recording_id
    controlled["derived_from_content_hash"] = source_recording_content_hash
    controlled["recording_content_hash"] = gy_content_hash(
        {key: value for key, value in controlled.items() if key != "recording_content_hash"}
    )
    n4_contract._validate_recording_fixture(controlled)  # type: ignore[arg-type]
    return controlled


def _duration_preserving_second_capture_recording(recording: dict[str, Any]) -> dict[str, Any]:
    """Derive a candidate-only fixture that keeps the draft's explicit six months.

    The missing parameter comes from the source draft, not from the schedule's
    unitless steps. The immutable source remains separately replayable.
    """
    n4_contract._validate_recording_fixture(recording)
    if (
        recording.get("recording_id") != _ORIGINAL_SECOND_CAPTURE_RECORDING_ID
        or recording.get("recording_content_hash") != _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH
    ):
        raise ValueError("duration_preserving_capture_source_mismatch")
    controlled = copy.deepcopy(recording)
    responses = controlled["responses"]
    _, draft = _recording_response_payload(responses, 0, expected_role="draft")
    draft_actions = draft.get("interventions")
    if not isinstance(draft_actions, list) or not draft_actions:
        raise ValueError("duration_preserving_capture_draft_missing")
    draft_action = draft_actions[0]
    if (
        not isinstance(draft_action, dict)
        or draft_action.get("mechanism_type") != "tax_relief_rate"
    ):
        raise ValueError("duration_preserving_capture_draft_action_changed")
    parameters = draft_action.get("parameters")
    if not isinstance(parameters, dict) or type(parameters.get("duration_months")) is not int:
        raise ValueError("duration_preserving_capture_duration_not_explicit")
    declared_months = parameters["duration_months"]
    if declared_months != 6:
        raise ValueError("duration_preserving_capture_declared_duration_changed")
    _, formalizer = _recording_response_payload(responses, 8, expected_role="formalizer")
    actions = formalizer["policy_spec"]["interventions"]
    if not actions or actions[0].get("kind") != "tax_relief_rate":
        raise ValueError("duration_preserving_capture_formalizer_action_changed")
    action_parameters = actions[0].get("params")
    if not isinstance(action_parameters, dict) or "duration_months" in action_parameters:
        raise ValueError("duration_preserving_capture_expected_omission_changed")
    action_parameters["duration_months"] = declared_months
    response_hash = _replace_recording_response_payload(
        controlled, response_index=8, payload=formalizer
    )
    fixture_id = (
        "synthetic_duration_preserving_second_capture_"
        + gy_content_hash(
            {
                "source_id": recording["recording_id"],
                "source_hash": recording["recording_content_hash"],
                "response_hash": response_hash,
            }
        ).removeprefix("sha256:")[:20]
    )
    controlled.update(
        recording_id=fixture_id,
        fixture_id=fixture_id,
        recording_source="synthetic_duration_preserving_second_capture",
        derived_from_recording_id=recording["recording_id"],
        derived_from_content_hash=recording["recording_content_hash"],
    )
    controlled["recording_content_hash"] = gy_content_hash(
        {key: value for key, value in controlled.items() if key != "recording_content_hash"}
    )
    if controlled["recording_content_hash"] != _DURATION_PRESERVING_SECOND_CAPTURE_CONTENT_HASH:
        raise ValueError("duration_preserving_capture_content_hash_changed")
    n4_contract._validate_recording_fixture(controlled)
    return controlled


def _validated_formalizer_payload_bundle(payload: dict[str, Any]) -> Any:
    """Validate synthetic formalizer input using the production normalization path."""
    from polisyos.ir.kernel.metrics import build_production_metric_taxonomy
    from polisyos.ir.trinity import TrinityBundle
    from polisyos.scientist.agent.formalizer import (
        _normalize_formalizer_payload_for_validation,
        _normalize_trinity_bundle_for_linker,
    )

    normalized, _ = _normalize_formalizer_payload_for_validation(
        payload,
        taxonomy=build_production_metric_taxonomy(),
        fail_unknown_metrics=False,
        schema_healing_mode="audit",
    )
    return _normalize_trinity_bundle_for_linker(TrinityBundle.model_validate(normalized))


def _reviewed_formalizer_payload_ref(payload: dict[str, Any]) -> str:
    """Bind a synthetic review to the exact validated bundle sent to the critic."""
    from polisyos.scientist.agent.critic import _reviewed_bundle_ref

    return _reviewed_bundle_ref(_validated_formalizer_payload_bundle(payload))


def _synthetic_n5_explicit_scope_recording(recording: dict[str, Any]) -> dict[str, Any]:
    """Create a separate test universe without asserting the historical population.

    The first overlay alone remains a negative control: retaining six months
    still cannot resolve the historical free-text population. This fixture
    declares new synthetic selectors in both draft and formalizer, and records
    the historic scope text as an explicitly unresolved correspondence.
    """
    duration_overlay = _duration_preserving_second_capture_recording(recording)
    controlled = copy.deepcopy(duration_overlay)
    responses = controlled["responses"]
    _, draft = _recording_response_payload(responses, 0, expected_role="draft")
    _, formalizer = _recording_response_payload(responses, 8, expected_role="formalizer")
    # The fixture parent is derived from the immutable source, not from this
    # new recording's own digest. This avoids a circular subject identity.
    draft["problem_frame_ref"] = _current_compiler_problem(recording).design_problem_id
    draft_actions = draft.get("interventions")
    formalizer_actions = formalizer["policy_spec"]["interventions"]
    if not isinstance(draft_actions, list) or len(draft_actions) != len(formalizer_actions):
        raise ValueError("synthetic_n5_scope_action_set_changed")
    scope_assumptions = []
    for index, (draft_action, action) in enumerate(
        zip(draft_actions, formalizer_actions, strict=True)
    ):
        if draft_action.get("mechanism_type") != action.get("kind"):
            raise ValueError("synthetic_n5_scope_action_order_changed")
        source_description = draft_action.pop("target_population", None)
        if not isinstance(source_description, str) or not source_description.strip():
            raise ValueError("synthetic_n5_source_population_description_missing")
        selector = {
            "kind": "predicate",
            "field": "id",
            "operator": "==",
            "value": f"synthetic_fixture_entity_{index + 1}",
        }
        draft_action["target"] = copy.deepcopy(selector)
        action["target"] = copy.deepcopy(selector)
        scope_assumptions.append(
            {
                "intervention_index": index,
                "source_population_description": source_description,
                "synthetic_target": selector,
                "correspondence_to_source": "not_established",
            }
        )
    draft["narrative"] = f"{_SYNTHETIC_N5_SCOPE_DISCLOSURE} {draft.get('narrative', '')}"
    draft_hash = _replace_recording_response_payload(controlled, response_index=0, payload=draft)
    controlled["response"] = copy.deepcopy(responses[0])
    formalizer_hash = _replace_recording_response_payload(
        controlled, response_index=8, payload=formalizer
    )
    _recording_response_payload(responses, 9, expected_role="critic")
    # The historical review names another bundle. This is a new synthetic
    # review of the actual test bundle, not a relabelled historical opinion.
    critic_payload = {
        "report_id": "synthetic-n5-explicit-scope-review",
        "ir_ref": _reviewed_formalizer_payload_ref(formalizer),
        "problem_frame_ref": draft["problem_frame_ref"],
        "verdict": "NEEDS_REVISION",
        "issues": [
            {
                "issue_id": f"synthetic-scope-{index + 1}",
                "category": "alignment",
                "severity": "warning",
                "message": "Fixture-only selector correspondence to the source is not established.",
                "location": f"policy_spec.interventions[{index}].target",
                "suggestion": "Keep this result candidate-only and resolve scope independently.",
            }
            for index in range(len(draft_actions))
        ],
        "alignment_score": 0.5,
        "completeness_score": 0.5,
        "overall_quality": 0.5,
        "reflexion_hint": _SYNTHETIC_N5_SCOPE_DISCLOSURE,
    }
    critic_hash = _replace_recording_response_payload(
        controlled, response_index=9, payload=critic_payload
    )
    fixture_id = (
        "synthetic_n5_explicit_scope_"
        + gy_content_hash(
            {
                "duration_overlay_hash": duration_overlay["recording_content_hash"],
                "draft_hash": draft_hash,
                "formalizer_hash": formalizer_hash,
                "critic_hash": critic_hash,
            }
        ).removeprefix("sha256:")[:20]
    )
    controlled.update(
        recording_id=fixture_id,
        fixture_id=fixture_id,
        recording_source="synthetic_n5_explicit_scope_second_capture",
        derived_from_recording_id=recording["recording_id"],
        derived_from_content_hash=recording["recording_content_hash"],
        intermediate_duration_overlay_id=duration_overlay["recording_id"],
        intermediate_duration_overlay_hash=duration_overlay["recording_content_hash"],
        synthetic_scope_assumptions=scope_assumptions,
        scope_disclosure=_SYNTHETIC_N5_SCOPE_DISCLOSURE,
        fixture_authority="candidate_only_not_external_evidence",
        critic_provenance="new_synthetic_review_not_historical_critique",
    )
    controlled["recording_content_hash"] = gy_content_hash(
        {key: value for key, value in controlled.items() if key != "recording_content_hash"}
    )
    n4_contract._validate_recording_fixture(controlled)
    return controlled


def _scoped_second_capture_recording(recording: dict[str, Any]) -> dict[str, Any]:
    """Declare two scopes while keeping all three original N4 proposals available."""
    scoped = copy.deepcopy(recording)
    _declare_controlled_draft(recording, scoped, overrides={})
    (
        draft_response_index,
        _,
        formalizer_response_indices,
        critic_response_index,
    ) = _select_synthetic_provider_stage_indices(
        recording, scoped, expected_formalizer_kind="procurement_shock_intensity"
    )
    response_rows = scoped["responses"]
    # The retained recording gives the review and the producer a fixed parent
    # before the derived recording is hashed.
    problem_frame_ref = _current_compiler_problem(recording).design_problem_id
    _, draft = _recording_response_payload(
        response_rows, draft_response_index, expected_role="draft"
    )
    draft["problem_frame_ref"] = problem_frame_ref
    draft_response_hash = _replace_recording_response_payload(
        scoped, response_index=draft_response_index, payload=draft
    )
    scoped["response"] = copy.deepcopy(response_rows[draft_response_index])
    response_hashes = []
    for response_index in formalizer_response_indices:
        _response, payload = _recording_response_payload(
            response_rows, response_index, expected_role="formalizer"
        )
        interventions = payload["policy_spec"]["interventions"]
        if [row.get("kind") for row in interventions] != [
            "tax_relief_rate",
            "procurement_shock_intensity",
            "credit_guarantee",
        ]:
            raise AssertionError("scoped_second_capture_action_order_changed")
        _declare_selected_child_scopes(
            interventions,
            tax_scope=("firms", "rural"),
            procurement_scope=("workers", "rural"),
        )
        for intervention in interventions:
            if intervention.get("kind") == "procurement_shock_intensity":
                params = intervention.get("params")
                if not isinstance(params, dict):
                    raise ValueError("scoped_second_capture_procurement_parameters_missing")
                intervention["params"] = {**params, "budget": 10}
        response_hashes.append(
            _replace_recording_response_payload(
                scoped, response_index=response_index, payload=payload
            )
        )
    _, reviewed_formalizer = _recording_response_payload(
        response_rows, formalizer_response_indices[-1], expected_role="formalizer"
    )
    scope_warning = (
        "Correspondence between this fixture scope and historical populations is unestablished."
    )
    critic_hash = _replace_recording_response_payload(
        scoped,
        response_index=critic_response_index,
        payload={
            "report_id": "synthetic-scoped-second-capture-review",
            "ir_ref": _reviewed_formalizer_payload_ref(reviewed_formalizer),
            "problem_frame_ref": problem_frame_ref,
            "verdict": "NEEDS_REVISION",
            "issues": [
                {
                    "issue_id": f"synthetic-component-scope-{index + 1}",
                    "category": "alignment",
                    "severity": "warning",
                    "message": scope_warning,
                    "location": f"policy_spec.interventions[{index}].target_population_type",
                    "suggestion": "Resolve the population independently before policy use.",
                }
                for index, action in enumerate(reviewed_formalizer["policy_spec"]["interventions"])
                if action["kind"] in {"tax_relief_rate", "procurement_shock_intensity"}
            ],
            "reflexion_hint": scope_warning,
        },
    )
    source_id = str(recording["recording_id"])
    source_hash = str(recording["recording_content_hash"])
    fixture_id = (
        "synthetic_scoped_second_capture_"
        + gy_content_hash(
            {
                "source_id": source_id,
                "source_hash": source_hash,
                "draft_response_hash": draft_response_hash,
                "response_hashes": response_hashes,
                "critic_hash": critic_hash,
            }
        ).removeprefix("sha256:")[:20]
    )
    scoped.update(
        recording_id=fixture_id,
        fixture_id=fixture_id,
        recording_source="synthetic_scoped_second_capture",
        derived_from_recording_id=source_id,
        derived_from_content_hash=source_hash,
        fixture_authority="candidate_only_not_external_evidence",
        critic_provenance="new_synthetic_review_not_historical_critique",
    )
    scoped["recording_content_hash"] = gy_content_hash(
        {key: value for key, value in scoped.items() if key != "recording_content_hash"}
    )
    n4_contract._validate_recording_fixture(scoped)  # type: ignore[arg-type]
    return scoped


def _three_child_recording(
    recording: dict[str, Any],
    *,
    outcome_variable: str,
    new_synthetic_critic_review: bool = False,
) -> dict[str, Any]:
    """Derive a three-action overlay and optionally issue a fresh synthetic critic receipt."""
    from polisyos.pdc import gy_content_hash

    source_recording_id = str(recording["recording_id"])
    source_recording_content_hash = str(recording["recording_content_hash"])
    del outcome_variable
    controlled = _controlled_procurement_recording(
        recording,
        outcome_variable="cells.output",
    )
    responses = controlled["responses"]
    if not isinstance(responses, list):
        raise AssertionError("controlled_recording_responses_not_list")
    (
        draft_response_index,
        _multipass_response_index,
        formalizer_response_indices,
        critic_response_index,
    ) = _select_synthetic_provider_stage_indices(
        recording,
        controlled,
        expected_formalizer_kind="procurement_shock_intensity",
    )
    # The source recording proposes credit_guarantee, which is not in the
    # tracked L6 owner. Adapt that third proposal into a candidate-only budget
    # action using the existing owner binding. This fixture asserts no law
    # authority or empirical downstream effect.
    expected_kind_order = (
        "tax_relief_rate",
        "procurement_shock_intensity",
        "budget_allocation_multiplier",
    )
    _draft_response, draft_payload = _recording_response_payload(
        responses, draft_response_index, expected_role="draft"
    )
    draft_interventions = draft_payload.get("interventions")
    if not isinstance(draft_interventions, list):
        raise AssertionError("controlled_recording_draft_interventions_missing")
    draft_procurement = [
        row
        for row in draft_interventions
        if isinstance(row, dict) and row.get("mechanism_type") == "procurement_shock_intensity"
    ]
    draft_guarantee = [
        row
        for row in draft_interventions
        if isinstance(row, dict) and row.get("mechanism_type") == "credit_guarantee"
    ]
    if len(draft_procurement) != 1 or len(draft_guarantee) != 1:
        raise AssertionError("controlled_recording_draft_source_candidates_not_unique")
    draft_procurement[0]["parameters"] = {
        "intensity": "1",
        "target_world_slot": "cells.distress_score",
        "sign": "decrease",
        "outcome_slots": ["cells.output"],
        "effect_path": [
            "procurement_shock_intensity",
            "cells.distress_score",
            "cells.output",
        ],
        "estimand": "average_treatment_effect",
    }
    draft_guarantee[0].update(
        {
            "name": "Tracked Budget Allocation Multiplier",
            "description": (
                "A candidate-only direct budget action on government.balance; its downstream "
                "effect remains unverified."
            ),
            "mechanism_type": "budget_allocation_multiplier",
            "parameters": {
                "multiplier": 0.5,
                "target_world_slot": "government.balance",
                "sign": "increase",
                "outcome_slots": ["government.balance"],
                "effect_path": [
                    "budget_allocation_multiplier",
                    "government.balance",
                    "government.balance",
                ],
                "estimand": "average_treatment_effect",
            },
            "rationale": (
                "This is a tracked candidate action for simulation only; no causal effect or "
                "policy authority is established."
            ),
        }
    )
    if [row.get("mechanism_type") for row in draft_interventions if isinstance(row, dict)] != list(
        expected_kind_order
    ):
        raise AssertionError("controlled_recording_draft_three_child_interventions_changed")
    draft_payload["narrative"] = (
        "A candidate-only source package combines the recorded tax and procurement actions "
        "with the tracked budget allocation multiplier. The actions are simulation inputs; "
        "their effects, coupling, and legal authority are not established."
    )
    draft_payload["rationale"] = (
        "The controlled source package preserves three separately tracked direct actions for "
        "candidate simulation. Their target, sign, outcome, path, and estimand fields remain "
        "candidate assertions; no downstream effect is treated as established."
    )
    draft_payload["alternatives_considered"] = []
    _replace_recording_response_payload(
        controlled, response_index=draft_response_index, payload=draft_payload
    )

    for response_index in formalizer_response_indices:
        response, payload = _recording_response_payload(
            responses, response_index, expected_role="formalizer"
        )
        interventions = payload["policy_spec"]["interventions"]
        procurement = [
            row for row in interventions if row.get("kind") == "procurement_shock_intensity"
        ]
        if len(procurement) != 1:
            raise AssertionError("controlled_recording_procurement_candidate_missing")
        procurement[0]["notes"] = [
            "Candidate-only direct procurement shock on cells.distress_score; cells.output "
            "is a candidate outcome path, not empirical effect evidence."
        ]
        procurement[0]["params"] = {
            "effect_path": [
                "procurement_shock_intensity",
                "cells.distress_score",
                "cells.output",
            ],
            "estimand": "average_treatment_effect",
            "intensity": "1",
            "outcome_slots": ["cells.output"],
            "sign": "decrease",
            "target_world_slot": "cells.distress_score",
        }
        parameters = payload["policy_spec"].get("parameters")
        if not isinstance(parameters, list):
            raise AssertionError("controlled_recording_parameters_not_list")
        procurement_parameters = [
            row
            for row in parameters
            if isinstance(row, dict)
            and row.get("intervention_id") == procurement[0].get("intervention_id")
            and row.get("param_path") == "intensity"
        ]
        if len(procurement_parameters) != 1:
            raise AssertionError("controlled_recording_procurement_parameter_missing")
        procurement_parameters[0]["default_value"] = "1"
        third = [row for row in interventions if row.get("kind") == "credit_guarantee"]
        if len(third) != 1:
            raise AssertionError("controlled_recording_third_candidate_missing")
        source_intervention_id = third[0].get("intervention_id")
        # Preserve the selected call's identity across inserted retry rows.
        call_index = response.get("call_index")
        if type(call_index) is not int or call_index < 0:
            raise ValueError("controlled_formalizer_call_index_not_established")
        synthetic_intervention_id = f"synthetic_budget_allocation_{call_index}"
        if not isinstance(source_intervention_id, str) or not source_intervention_id:
            raise AssertionError("controlled_recording_third_candidate_identity_missing")
        third[0].update(
            {
                "intervention_id": synthetic_intervention_id,
                "kind": "budget_allocation_multiplier",
                "notes": [
                    "Candidate-only budget action bound to the tracked owner mechanism "
                    "and direct government.balance slot. The downstream effect remains "
                    "unverified; no law authority or empirical effect is asserted."
                ],
                "params": {
                    "effect_path": [
                        "budget_allocation_multiplier",
                        "government.balance",
                        "government.balance",
                    ],
                    "estimand": "average_treatment_effect",
                    "multiplier": "0.5",
                    "outcome_slots": ["government.balance"],
                    "sign": "increase",
                    "target_world_slot": "government.balance",
                },
            }
        )
        payload["policy_spec"]["description"] = (
            "Synthetic three-intervention candidate combining tax relief, procurement "
            "stabilization, and the tracked budget allocation multiplier owner action."
        )
        if not any(
            isinstance(parameter, dict)
            and parameter.get("intervention_id") == source_intervention_id
            for parameter in parameters
        ):
            raise AssertionError("controlled_recording_third_parameter_missing")
        payload["policy_spec"]["parameters"] = [
            parameter
            for parameter in parameters
            if not (
                isinstance(parameter, dict)
                and parameter.get("intervention_id") == source_intervention_id
            )
        ]
        payload["policy_spec"]["parameters"].append(
            {
                "default_value": "0.5",
                "intervention_id": synthetic_intervention_id,
                "max_value": "2.0",
                "min_value": "0.0",
                "param_id": "multiplier",
                "param_path": "multiplier",
            }
        )
        model_spec = payload.get("model_spec")
        if isinstance(model_spec, dict):
            assumptions = model_spec.get("assumptions")
            if isinstance(assumptions, list):
                for assumption in assumptions:
                    if not isinstance(assumption, dict):
                        continue
                    if "credit_guarantee" in str(assumption.get("assumption_id", "")):
                        assumption.update(
                            {
                                "assumption_id": f"synthetic_budget_candidate_{call_index}",
                                "description": (
                                    "The budget candidate is a synthetic test input bound "
                                    "to the tracked L6 owner action. Its downstream effect "
                                    "is unverified, and no law authority is asserted."
                                ),
                            }
                        )
        _replace_recording_response_payload(
            controlled, response_index=response_index, payload=payload
        )
        if [row.get("kind") for row in interventions] != list(expected_kind_order):
            raise AssertionError("controlled_recording_three_child_interventions_changed")

    _critic_response, critic_payload = _recording_response_payload(
        responses, critic_response_index, expected_role="critic"
    )
    critic_issues = critic_payload.get("issues")
    if not isinstance(critic_issues, list):
        raise AssertionError("controlled_recording_critic_issues_missing")
    source_issues_by_id: dict[str, dict[str, Any]] = {}
    for issue in critic_issues:
        if not isinstance(issue, dict) or not isinstance(issue.get("issue_id"), str):
            continue
        issue_id = issue["issue_id"]
        if issue_id in source_issues_by_id:
            raise AssertionError("controlled_recording_critic_issue_id_not_unique:" + issue_id)
        source_issues_by_id[issue_id] = issue
    expected_replaced_issue_sources = {
        "COMPLIANCE-001": (
            "COMPLIANCE",
            "policy_spec.interventions[2].kind",
            (
                "msme_working_capital_guarantee",
                "kind='credit_guarantee'",
                "not listed in the ProblemFrame's allowed_operator_kinds",
            ),
        ),
        "ALIGNMENT-001": (
            "ALIGNMENT",
            "policy_spec.interventions[2].params",
            (
                "none of the interventions explicitly include a fiscal cap",
                "A credit guarantee without an exposure cap directly creates unbounded contingent liability",
            ),
        ),
        "FEASIBILITY-001": (
            "FEASIBILITY",
            "policy_spec.interventions[2].target",
            (
                "The credit guarantee intervention targets all agents via predicate id == all",
                "increase fiscal exposure",
            ),
        ),
        "COMPLETENESS-001": (
            "COMPLETENESS",
            "policy_spec.interventions",
            ("budget_allocation_multiplier", "not utilized"),
        ),
    }
    for issue_id, (category, location, message_markers) in expected_replaced_issue_sources.items():
        issue = source_issues_by_id.get(issue_id)
        message = issue.get("message") if issue is not None else None
        if (
            issue is None
            or issue.get("category") != category
            or issue.get("location") != location
            or not isinstance(message, str)
            or any(marker not in message for marker in message_markers)
        ):
            raise AssertionError("controlled_recording_replaced_critic_source_mismatch:" + issue_id)

    _formalizer_response, formalizer_payload = _recording_response_payload(
        responses, formalizer_response_indices[-1], expected_role="formalizer"
    )
    formalizer_actions = formalizer_payload["policy_spec"]["interventions"]
    budget_actions = [
        row
        for row in formalizer_actions
        if isinstance(row, dict) and row.get("kind") == "budget_allocation_multiplier"
    ]
    budget_params = budget_actions[0].get("params") if len(budget_actions) == 1 else None
    budget_notes = budget_actions[0].get("notes") if len(budget_actions) == 1 else None
    if (
        not isinstance(budget_params, dict)
        or budget_params.get("target_world_slot") != "government.balance"
        or budget_params.get("multiplier") != "0.5"
        or not isinstance(budget_notes, list)
        or not any("candidate-only" in str(note).casefold() for note in budget_notes)
    ):
        raise AssertionError("controlled_recording_budget_candidate_body_not_established")

    alignment_issue = dict(source_issues_by_id["ALIGNMENT-001"])
    alignment_message = str(alignment_issue["message"])
    guarantee_liability_clause = " A credit guarantee without an exposure cap directly creates unbounded contingent liability."
    if (
        guarantee_liability_clause not in alignment_message
        or "none of the interventions explicitly include a fiscal cap" not in alignment_message
    ):
        raise AssertionError("controlled_recording_alignment_source_clause_not_established")
    alignment_issue["message"] = alignment_message.replace(guarantee_liability_clause, "")
    if "credit guarantee" in str(alignment_issue["message"]).casefold():
        raise AssertionError("controlled_recording_alignment_retained_removed_action_claim")
    alignment_issue["location"] = "policy_spec.interventions"
    alignment_issue["suggestion"] = (
        "Consider an explicit fiscal cap, budget ceiling, or cost-limiting parameter for the "
        "candidate package; this candidate-only budget action does not establish a binding cap."
    )
    adapted_issue_ids = {"ALIGNMENT-001"}
    removed_issue_ids = {"COMPLIANCE-001", "FEASIBILITY-001", "COMPLETENESS-001"}
    critic_payload["issues"] = [
        alignment_issue
        if isinstance(issue, dict) and issue.get("issue_id") in adapted_issue_ids
        else issue
        for issue in critic_issues
        if not isinstance(issue, dict) or issue.get("issue_id") not in removed_issue_ids
    ]
    if new_synthetic_critic_review:
        # The controlled response body was changed for this candidate. The
        # synthetic provider will bind a new review to the exact prompt it
        # receives; retaining the old subject refs would replay historical
        # approval across a different bundle.
        critic_payload["report_id"] = _SYNTHETIC_SCOPE_REVIEW_ID
        critic_payload.pop("ir_ref", None)
        critic_payload.pop("problem_frame_ref", None)
    _replace_recording_response_payload(
        controlled, response_index=critic_response_index, payload=critic_payload
    )

    fixture_id = (
        "synthetic_three_n4_children_"
        + gy_content_hash(
            {
                "base_recording_id": source_recording_id,
                "base_content_hash": source_recording_content_hash,
                "response_hashes": [
                    row.get("raw_response_hash") for row in responses if isinstance(row, dict)
                ],
            }
        ).removeprefix("sha256:")[:20]
    )
    controlled["recording_id"] = fixture_id
    controlled["fixture_id"] = fixture_id
    controlled["recording_source"] = "synthetic_three_child_overlay_of_recorded_capture"
    controlled["derived_from_recording_id"] = source_recording_id
    controlled["derived_from_content_hash"] = source_recording_content_hash
    if new_synthetic_critic_review:
        controlled["fixture_authority"] = "candidate_only_not_external_evidence"
        controlled["critic_provenance"] = "new_synthetic_review_not_historical_critique"
    controlled["recording_content_hash"] = gy_content_hash(
        {key: value for key, value in controlled.items() if key != "recording_content_hash"}
    )
    n4_contract._validate_recording_fixture(controlled)  # type: ignore[arg-type]
    return controlled


def _persist_compiled_run_with_incomplete_child_set(
    *,
    store: Any,
    compiled_ref: Any,
    tenant_id: str,
    cell_id: str,
):
    """Persist a self-consistent compiled ref to a source-incomplete child-set artifact."""
    from polisyos.core import canon
    from polisyos.core.artifacts import ArtifactWriteOptions
    from polisyos.core.artifacts.manifest import ArtifactTenantContextInfo, SchemaInfo
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.pdc import gy_artifact_self_identity_projection, gy_content_hash
    from polisyos.runtime.http.services.control.generation_cycle import (
        CompiledRecursiveGenerationCycleRun,
    )
    from polisyos.runtime.quality.recursive_generation_cycle import (
        RecursiveLeafContextOwner,
        RecursiveN4ChildProfileSetV1,
    )

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        compiled = CompiledRecursiveGenerationCycleRun.model_validate(
            canon.from_canonical_bytes(store.get_bytes(compiled_ref))
        )
        child_set_ref = compiled.n4_child_profile_set_ref
        assert child_set_ref is not None
        original_set = RecursiveN4ChildProfileSetV1.model_validate(
            canon.from_canonical_bytes(store.get_bytes(child_set_ref))
        )
    if len(original_set.children) < 2:
        raise AssertionError("n4_incomplete_child_set_control_requires_multiple_children")
    incomplete_set = _hashed_model(
        RecursiveN4ChildProfileSetV1,
        {
            **original_set.model_dump(mode="python", exclude={"content_hash"}),
            "children": original_set.children[:-1],
        },
        hash_fn=gy_content_hash,
    )
    assert len(incomplete_set.children) == len(original_set.children) - 1
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        incomplete_set_ref = store.put_json(
            incomplete_set.model_dump(mode="json"),
            RecursiveLeafContextOwner._n4_child_profile_set_write_options(incomplete_set),
            canon_spec=canon.CanonSpec(forbid_floats=False),
        )

    compiled_fields = compiled.model_dump(mode="python", exclude={"content_hash"})
    compiled_fields["n4_child_profile_set_ref"] = incomplete_set_ref
    draft = compiled.model_copy(
        update={
            "n4_child_profile_set_ref": incomplete_set_ref,
            "content_hash": "sha256:" + "0" * 64,
        },
    )
    identity_payload = gy_artifact_self_identity_projection(draft)
    recursive_payload = dict(identity_payload["recursive_run"])
    recursive_payload.pop("leaf_nodes", None)
    identity_payload["recursive_run"] = recursive_payload
    compiled_fields["content_hash"] = gy_content_hash(identity_payload)
    incomplete_compiled = CompiledRecursiveGenerationCycleRun.model_validate(compiled_fields)
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        incomplete_compiled_ref = store.put_json(
            incomplete_compiled.model_dump(mode="json"),
            ArtifactWriteOptions(
                kind="runtime.compiled_recursive_generation_cycle",
                media_type="application/json",
                schema=SchemaInfo(
                    name="polisyos.runtime.CompiledRecursiveGenerationCycleRun",
                    version="1.0",
                ),
                tenant_context=ArtifactTenantContextInfo(
                    tenant_id=tenant_id,
                    cell_id=cell_id,
                ),
            ),
            canon_spec=canon.CanonSpec(forbid_floats=False),
        )
    return incomplete_compiled_ref, incomplete_set_ref


def _seed_controlled_selected_skg_source(
    tmp_path: Path,
    *,
    recorded_problem: Any,
    source_root: Path | None = None,
) -> ControlledSKGSourceSelection:
    """Use the canonical producer for a candidate-only variable-identity SKG."""
    return _build_candidate_only_skg_source(
        tmp_path,
        recorded_problem=recorded_problem,
        source_root=source_root,
    )


def _source_component_rule_spec(organ_run: Any, child: Any) -> tuple[str, str, dict[str, Any]]:
    """Bind the configured rule to exact source-atom coordinates and parameter domain."""
    matches = tuple(
        candidate
        for candidate in organ_run.result.candidates
        if candidate.atom.content_hash in child.source_atom_refs
    )
    bundle = organ_run.trinity_bundle
    if (
        bundle is None
        or not matches
        or sorted(item.atom.content_hash for item in matches) != sorted(child.source_atom_refs)
    ):
        raise ValueError("controlled_component_source_not_unique")
    coordinates = {
        (item.atom.operator_kind.trinity_kind, tuple(item.atom.target_world_slots))
        for item in matches
    }
    if len(coordinates) != 1:
        raise ValueError("controlled_component_source_rule_not_unique")
    operator_kind, target_world_slots = next(iter(coordinates))
    if len(target_world_slots) != 1:
        raise ValueError("controlled_component_source_rule_target_not_unique")
    return (
        operator_kind,
        target_world_slots[0],
        _common_component_domain(
            bundle.policy_spec, tuple(item.atom.intervention_id for item in matches)
        ),
    )


def _common_component_domain(policy: Any, intervention_ids: tuple[str, ...]) -> dict[str, Any]:
    """Require one declared domain across every source of the same exploration child."""
    if not intervention_ids or len(set(intervention_ids)) != len(intervention_ids):
        raise ValueError("controlled_component_source_not_unique")
    domains: dict[str, dict[str, Any]] = {}
    for intervention_id in intervention_ids:
        actions = tuple(i for i in policy.interventions if i.intervention_id == intervention_id)
        parameters = tuple(i for i in policy.parameters if i.intervention_id == intervention_id)
        if len(actions) != 1 or len(parameters) != 1:
            raise ValueError("controlled_component_parameter_domain_not_unique")
        action, spec = actions[0], parameters[0]
        parameter_id = spec.param_path.removeprefix("params.")
        if "." in parameter_id or parameter_id not in action.params:
            raise ValueError("controlled_component_parameter_path_not_atomic")
        if spec.min_value is None or spec.max_value is None:
            raise ValueError("controlled_component_parameter_bounds_missing")
        if len(intervention_ids) > 1 and action.params[parameter_id] != spec.default_value:
            raise ValueError("controlled_component_parameter_default_unbound")
        # Only the local IDs and the varied coordinate may differ. Selector,
        # schedule, other arguments, bounds and parameter semantics must agree.
        basis = {
            "action": action.model_dump(
                mode="json", exclude={"intervention_id": True, "params": {parameter_id}}
            ),
            "parameter": spec.model_dump(
                mode="json", exclude={"param_id", "intervention_id", "default_value"}
            ),
        }
        domains[gy_content_hash(basis)] = {
            "parameter_id": parameter_id,
            "minimum": Decimal(str(spec.min_value)),
            "maximum": Decimal(str(spec.max_value)),
            "parameter_context": {
                name: value for name, value in action.params.items() if name != parameter_id
            },
        }
    if len(domains) != 1:
        raise ValueError("controlled_component_parameter_domain_not_unique")
    return next(iter(domains.values()))


def _replace_recording_response_payload(
    recording: dict[str, Any],
    *,
    response_index: int,
    payload: dict[str, Any],
) -> str:
    """Replace one synthetic response and return its recomputed content hash."""
    responses = recording.get("responses")
    if not isinstance(responses, list) or not 0 <= response_index < len(responses):
        raise ValueError("child_provider_response_index_not_established")
    response = responses[response_index]
    if not isinstance(response, dict) or response.get("status") != "success":
        raise ValueError("child_provider_source_response_not_successful")
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    response["raw_response"] = encoded
    response["raw_llm_response"] = copy.deepcopy(payload)
    response["parsed"] = copy.deepcopy(payload)
    response_hash = gy_content_hash(encoded)
    response["raw_response_hash"] = response_hash
    return response_hash


def _bind_child_formalizer_frame(
    formalizer_payload: dict[str, Any],
    *,
    child_problem: Any,
) -> None:
    """Bind child identity and narrative while preserving the typed source domain."""
    problem_frame = formalizer_payload.get("problem_frame")
    if not isinstance(problem_frame, dict):
        raise ValueError("child_provider_problem_frame_not_established")
    problem_frame["problem_id"] = str(child_problem.design_problem_id)
    problem_frame["narrative"] = child_problem.problem_statement


def _child_conditioned_synthetic_provider_profile(
    *,
    source_recording: dict[str, Any],
    base_controlled_recording: dict[str, Any],
    organ_run: Any,
    parent_problem: Any,
    child: Any,
    child_profile_selection_ref: str,
    evidence_root: Path,
    prior_child_problem_ref: str | None = None,
    live_parent_result: Any = None,
):
    """Build a source-atom-bound synthetic N4 profile for one admitted child.

    The immutable recorded capture remains the lineage root. This fixture derives
    new stage responses from the exact child atom and its declared intervention
    and parameter specification; the derived responses are candidate-only inputs.
    """
    from polisyos.runtime.quality.cycle_substrate import (
        cycle_job_design_problem_ref,
        generic_n4_child_profile_selection_ref,
    )
    from polisyos.runtime.quality.design_generation import GenerationUnderAResult

    if (
        type(organ_run.result) is not GenerationUnderAResult
        or (prior_child_problem_ref is None) != (live_parent_result is None)
        or (
            live_parent_result is not None
            and type(live_parent_result) is not GenerationUnderAResult
        )
        or organ_run.trinity_bundle is None
        or type(child.source_atom_refs) is not tuple
        or len(child.source_atom_refs) != 1
        or not isinstance(child_profile_selection_ref, str)
        or not child_profile_selection_ref.startswith("sha256:")
        or (
            prior_child_problem_ref is not None
            and (
                not isinstance(prior_child_problem_ref, str)
                or len(prior_child_problem_ref) != 71
                or not prior_child_problem_ref.startswith("sha256:")
                or any(char not in "0123456789abcdef" for char in prior_child_problem_ref[7:])
            )
        )
    ):
        raise ValueError("child_provider_source_atom_join_not_established")
    source_result = organ_run.result if live_parent_result is None else live_parent_result
    source_result_ref = gy_content_hash(source_result.model_dump(mode="json"))
    parent_problem_ref = cycle_job_design_problem_ref(parent_problem)
    if (
        source_result.design_problem_ref != parent_problem_ref
        or child.source_result_ref != source_result_ref
        or generic_n4_child_profile_selection_ref(
            child.problem,
            parent_problem_ref=parent_problem_ref,
            source_result_ref=child.source_result_ref,
            source_atom_refs=child.source_atom_refs,
            semantic_ref=child.semantic_ref,
        )
        != child_profile_selection_ref
    ):
        raise ValueError("child_provider_source_result_ref_mismatch")
    source_atom_refs = tuple(sorted(str(ref) for ref in child.source_atom_refs))
    if len(source_atom_refs) != 1:
        raise ValueError("child_provider_source_atom_ref_not_unique")
    candidates = tuple(
        row for row in source_result.candidates if row.atom.content_hash in source_atom_refs
    )
    if len(candidates) != 1:
        raise ValueError("child_provider_source_atom_candidate_not_unique")
    candidate = candidates[0]
    atom = candidate.atom
    operator_kind = str(
        getattr(atom.operator_kind.trinity_kind, "value", atom.operator_kind.trinity_kind)
    )
    target_slots = tuple(sorted(str(slot) for slot in atom.target_world_slots))
    child_levers = tuple(child.problem.candidate_lever_space.candidate_levers)
    if len(child_levers) != 1:
        raise ValueError("child_provider_child_lever_not_unique")
    (lever,) = child_levers
    if lever.operator_kind != operator_kind or target_slots != (lever.target_slot,):
        raise ValueError("child_provider_child_lever_atom_mismatch")

    bundle = organ_run.trinity_bundle
    intervention_id = str(atom.intervention_id)
    interventions = tuple(
        row for row in bundle.policy_spec.interventions if row.intervention_id == intervention_id
    )
    parameters = tuple(
        row for row in bundle.policy_spec.parameters if row.intervention_id == intervention_id
    )
    if len(interventions) != 1 or len(parameters) != 1:
        raise ValueError("child_provider_original_intervention_parameter_not_unique")
    intervention = interventions[0]
    parameter = parameters[0]
    if (
        str(getattr(intervention.kind, "value", intervention.kind)) != operator_kind
        or parameter.param_path.startswith("params.")
        or "." in parameter.param_path
        or parameter.min_value is None
        or parameter.max_value is None
    ):
        raise ValueError("child_provider_original_component_spec_not_atomic")
    atom_params = dict(atom.direct_effect_bundle.params)
    intervention_params = dict(intervention.params)
    if atom_params != intervention_params:
        raise ValueError("child_provider_atom_original_intervention_params_mismatch")

    (
        draft_response_index,
        multipass_response_index,
        formalizer_response_indices,
        critic_response_index,
    ) = _select_synthetic_provider_stage_indices(
        source_recording,
        base_controlled_recording,
        expected_formalizer_kind=operator_kind,
    )
    source_formalizer_index = formalizer_response_indices[-1]
    source_responses = source_recording.get("responses")
    source_draft, draft_payload = _recording_response_payload(
        source_responses, draft_response_index, expected_role="draft"
    )
    source_multipass, multipass_payload = _recording_response_payload(
        source_responses, multipass_response_index, expected_role="drafter_multipass"
    )
    source_formalizer, formalizer_payload = _recording_response_payload(
        source_responses, source_formalizer_index, expected_role="formalizer"
    )
    source_critic, critic_payload = _recording_response_payload(
        source_responses, critic_response_index, expected_role="critic"
    )
    policy_payload = formalizer_payload.get("policy_spec")
    if not isinstance(policy_payload, dict):
        raise ValueError("child_provider_original_policy_spec_not_established")
    raw_interventions = policy_payload.get("interventions")
    raw_parameters = policy_payload.get("parameters")
    if not isinstance(raw_interventions, list) or not isinstance(raw_parameters, list):
        raise ValueError("child_provider_original_policy_members_not_established")
    raw_intervention_rows = tuple(
        row
        for row in raw_interventions
        if isinstance(row, dict) and row.get("intervention_id") == intervention_id
    )
    raw_parameter_rows = tuple(
        row
        for row in raw_parameters
        if isinstance(row, dict) and row.get("intervention_id") == intervention_id
    )
    if len(raw_intervention_rows) != 1 or len(raw_parameter_rows) != 1:
        raise ValueError("child_provider_original_wire_member_not_unique")
    raw_intervention = raw_intervention_rows[0]
    raw_parameter = raw_parameter_rows[0]
    if (
        raw_intervention.get("kind") != operator_kind
        or raw_intervention.get("params") != intervention_params
        or raw_intervention.get("params", {}).get("target_world_slot") != lever.target_slot
        or raw_parameter.get("param_id") != parameter.param_id
        or raw_parameter.get("param_path") != parameter.param_path
        or Decimal(str(raw_parameter.get("default_value"))) != Decimal(str(parameter.default_value))
        or Decimal(str(raw_parameter.get("min_value"))) != Decimal(str(parameter.min_value))
        or Decimal(str(raw_parameter.get("max_value"))) != Decimal(str(parameter.max_value))
    ):
        raise ValueError("child_provider_original_wire_semantics_mismatch")

    draft_interventions = draft_payload.get("interventions")
    if not isinstance(draft_interventions, list):
        raise ValueError("child_provider_original_draft_interventions_missing")
    parameter_name = parameter.param_path
    draft_matches = tuple(
        (index, row)
        for index, row in enumerate(draft_interventions)
        if isinstance(row, dict)
        and row.get("mechanism_type") == operator_kind
        and isinstance(row.get("parameters"), dict)
        and row["parameters"].get("target_world_slot") == lever.target_slot
        and Decimal(str(row["parameters"].get(parameter_name)))
        == Decimal(str(parameter.default_value))
    )
    if len(draft_matches) != 1:
        raise ValueError("child_provider_original_draft_candidate_not_unique")
    source_draft_index, selected_draft = draft_matches[0]
    draft_name = selected_draft.get("name")
    if not isinstance(draft_name, str) or not draft_name:
        raise ValueError("child_provider_original_draft_candidate_name_missing")

    child_problem = child.problem
    child_problem_ref = cycle_job_design_problem_ref(child_problem)
    child_frame_id = str(child_problem.design_problem_id)
    formalizer_index = raw_interventions.index(raw_intervention)

    child_recording = copy.deepcopy(base_controlled_recording)
    source_response_hashes = {
        "draft": source_draft["raw_response_hash"],
        "drafter_multipass": source_multipass["raw_response_hash"],
        "drafter_consolidation": source_draft["raw_response_hash"],
        "formalizer": source_formalizer["raw_response_hash"],
        "critic": source_critic["raw_response_hash"],
    }
    source_stage_indexes = (
        (draft_response_index, source_draft["raw_response_hash"]),
        (multipass_response_index, source_multipass["raw_response_hash"]),
        (source_formalizer_index, source_formalizer["raw_response_hash"]),
        (critic_response_index, source_critic["raw_response_hash"]),
    )
    if any(
        child_recording["responses"][index]["raw_response_hash"] != source_hash
        for index, source_hash in source_stage_indexes
    ):
        raise ValueError("child_provider_base_stage_not_source_identical")

    subject_suffix = (
        "_" + child_problem_ref.removeprefix("sha256:") if prior_child_problem_ref else ""
    )
    projected_draft = copy.deepcopy(selected_draft)
    projected_intervention = copy.deepcopy(raw_intervention)
    projected_parameter = copy.deepcopy(raw_parameter)
    if prior_child_problem_ref is not None:
        # The synthetic challenger varies one declared input. Keep the recorded
        # atom and its range intact for the provenance and replay checks below.
        low, high = Decimal(str(parameter.min_value)), Decimal(str(parameter.max_value))
        default = Decimal(str(parameter.default_value))
        if not low <= default <= high or low == high:
            raise ValueError("child_revision_parameter_range_missing")
        alternate = (low + high) / 2
        if alternate == default:
            alternate = (low + default) / 2
        revised_value = str(alternate)
        projected_draft["parameters"][parameter_name] = revised_value
        projected_intervention["params"][parameter_name] = revised_value
        projected_parameter["default_value"] = revised_value
    draft_payload["draft_id"] = (
        "synthetic_child_"
        + child_profile_selection_ref.removeprefix("sha256:")[:16]
        + subject_suffix
    )
    draft_payload["problem_frame_ref"] = child_frame_id
    draft_payload["narrative"] = str(selected_draft.get("description") or draft_name)
    draft_payload["rationale"] = (
        str(selected_draft.get("rationale") or "")
        + " Synthetic child response derived from the exact parent source atom; "
        "effect and authority remain unestablished."
    ).strip()
    draft_payload["interventions"] = [projected_draft]
    draft_payload["alternatives_considered"] = []
    draft_payload.pop("confidence", None)
    draft_hash = _replace_recording_response_payload(
        child_recording,
        response_index=draft_response_index,
        payload=draft_payload,
    )

    findings = multipass_payload.get("findings")
    if not isinstance(findings, list):
        raise ValueError("child_provider_original_multipass_findings_missing")
    sibling_names = {
        str(row.get("name"))
        for row in draft_interventions
        if isinstance(row, dict) and row.get("name") and row.get("name") != draft_name
    }
    selected_findings = []
    for finding in findings:
        if (
            not isinstance(finding, dict)
            or finding.get("affected_intervention") != draft_name
            or finding.get("anchor") != f"intervention:{source_draft_index}"
        ):
            continue
        description = str(finding.get("description") or "")
        suggestion = str(finding.get("suggested_fix") or "")
        if any(name.lower() in f"{description} {suggestion}".lower() for name in sibling_names):
            continue
        selected = copy.deepcopy(finding)
        selected["anchor"] = "intervention:0"
        selected_findings.append(selected)
    multipass_payload["findings"] = selected_findings
    multipass_payload.pop("confidence_adjustment", None)
    multipass_hash = _replace_recording_response_payload(
        child_recording,
        response_index=multipass_response_index,
        payload=multipass_payload,
    )

    _bind_child_formalizer_frame(formalizer_payload, child_problem=child_problem)
    policy_payload["interventions"] = [projected_intervention]
    policy_payload["parameters"] = [projected_parameter]
    policy_payload["description"] = str(selected_draft.get("description") or draft_name)
    if "problem_frame_ref" in policy_payload:
        policy_payload["problem_frame_ref"] = child_frame_id
    model_payload = formalizer_payload.get("model_spec")
    if not isinstance(model_payload, dict):
        raise ValueError("child_provider_model_spec_not_established")
    # Parent-level assumptions are not projected to the child candidate.
    model_payload["assumptions"] = []
    formalizer_hash = _replace_recording_response_payload(
        child_recording,
        response_index=source_formalizer_index,
        payload=formalizer_payload,
    )

    issues = critic_payload.get("issues")
    if not isinstance(issues, list):
        raise ValueError("child_provider_original_critic_issues_missing")
    projected_issues = []
    sibling_ids = {
        str(row.get("intervention_id"))
        for row in raw_interventions
        if isinstance(row, dict) and row.get("intervention_id") != intervention_id
    }
    sibling_names_lower = {name.lower() for name in sibling_names}
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        location = str(issue.get("location") or "")
        selected_path = f"policy_spec.interventions[{formalizer_index}]"
        is_child_issue = location == selected_path or location.startswith(selected_path + ".")
        is_shared_model_issue = location.startswith("model_spec.")
        if not (is_child_issue or is_shared_model_issue):
            continue
        text = " ".join(
            str(issue.get(key) or "") for key in ("message", "suggestion", "location")
        ).lower()
        if any(sibling_id.lower() in text for sibling_id in sibling_ids) or any(
            sibling_name in text for sibling_name in sibling_names_lower
        ):
            continue
        selected_issue = copy.deepcopy(issue)
        selected_issue["issue_id"] = (
            "child_"
            + child_profile_selection_ref.removeprefix("sha256:")[:10]
            + "_"
            + str(issue.get("issue_id") or "issue")
        )
        if is_child_issue:
            selected_issue["location"] = (
                "policy_spec.interventions[0]" + location[len(selected_path) :]
            )
        projected_issues.append(selected_issue)
    critic_payload["issues"] = projected_issues
    critic_payload["report_id"] = (
        "synthetic-child-critic-"
        + child_profile_selection_ref.removeprefix("sha256:")[:16]
        + subject_suffix
    )
    critic_payload["problem_frame_ref"] = child_frame_id
    critic_payload["ir_ref"] = _reviewed_formalizer_payload_ref(formalizer_payload)
    critic_payload["reflexion_hint"] = (
        "Synthetic child critique projection: sibling-specific findings and parent-wide "
        "scores are not carried into this child view."
    )
    for score_name in ("alignment_score", "completeness_score", "overall_quality"):
        critic_payload.pop(score_name, None)
    critic_hash = _replace_recording_response_payload(
        child_recording,
        response_index=critic_response_index,
        payload=critic_payload,
    )

    child_fixture_id = (
        "synthetic_n4_child_"
        + child_profile_selection_ref.removeprefix("sha256:")[:20]
        + subject_suffix
    )
    child_recording.update(
        {
            "fixture_id": child_fixture_id,
            "recording_id": child_fixture_id,
            "recording_source": "synthetic_child_conditioned_stage_projection",
            "derived_from_recording_id": source_recording["recording_id"],
            "derived_from_content_hash": source_recording["recording_content_hash"],
            "parent_synthetic_recording_id": base_controlled_recording.get("recording_id"),
            "parent_synthetic_recording_content_hash": base_controlled_recording.get(
                "recording_content_hash"
            ),
            "child_problem_ref": child_problem_ref,
            "child_profile_selection_ref": child_profile_selection_ref,
            "child_source_result_ref": source_result_ref,
            "child_source_atom_refs": list(source_atom_refs),
            "child_intervention_id": intervention_id,
            "child_parameter_spec": parameter.model_dump(mode="json"),
            "child_original_formalizer_intervention": copy.deepcopy(raw_intervention),
            "child_original_formalizer_parameter": copy.deepcopy(raw_parameter),
            "child_parent_response_hashes": source_response_hashes,
            "child_projected_response_hashes": {
                "draft": draft_hash,
                "drafter_multipass": multipass_hash,
                "drafter_consolidation": draft_hash,
                "formalizer": formalizer_hash,
                "critic": critic_hash,
            },
            "child_projection_basis": (
                "exact_owner_child_source_atom_to_original_intervention_and_parameter_spec"
            ),
            "authority": "candidate_only_not_external_evidence",
        }
    )
    if prior_child_problem_ref is not None:
        child_recording["child_reissued_from_problem_ref"] = prior_child_problem_ref
        child_recording["child_projection_basis"] = (
            "synthetic_revision_within_owner_parameter_range"
        )
        child_recording["child_revised_parameter"] = projected_parameter
    child_recording["recording_content_hash"] = gy_content_hash(
        {key: value for key, value in child_recording.items() if key != "recording_content_hash"}
    )
    n4_contract._validate_recording_fixture(child_recording)  # type: ignore[arg-type]

    provider_profile = synthetic_controlled_candidate_provider_profile(
        source_recording,
        child_recording,
        problem=child_problem,
        evidence_root=evidence_root,
    )
    provider_profile = dataclasses.replace(
        provider_profile,
        profile_selection_ref=child_profile_selection_ref,
        bound_subject_ref=child_problem_ref if prior_child_problem_ref else None,
    )
    projection_root = evidence_root / "child-projections"
    projection_root.mkdir(parents=True, exist_ok=True)
    projection_path = projection_root / (
        child_profile_selection_ref.removeprefix("sha256:") + subject_suffix + ".json"
    )
    with projection_path.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(child_recording, sort_keys=True, indent=2) + "\n")
    return provider_profile


def _child_conditioned_provider_profile_bindings(
    *,
    parent_problem: Any,
    children: Sequence[Any],
    child_profiles_by_selection_ref: Mapping[str, Any],
) -> dict[str, tuple[str, Any]]:
    """Bind admitted actual child subjects to their selected prepared profiles."""
    from polisyos.runtime.quality.cycle_substrate import (
        cycle_job_design_problem_ref,
        generic_n4_child_profile_selection_ref,
    )

    parent_problem_ref = cycle_job_design_problem_ref(parent_problem)
    bindings: dict[str, tuple[str, Any]] = {}
    for child in children:
        selection_ref = generic_n4_child_profile_selection_ref(
            child.problem,
            parent_problem_ref=parent_problem_ref,
            source_result_ref=child.source_result_ref,
            source_atom_refs=child.source_atom_refs,
            semantic_ref=child.semantic_ref,
        )
        profile = child_profiles_by_selection_ref.get(selection_ref)
        if profile is None or profile.profile_selection_ref != selection_ref:
            raise ValueError("child_conditioned_provider_selection_not_admitted")
        subject_ref = cycle_job_design_problem_ref(child.problem)
        if subject_ref in bindings:
            raise ValueError("child_conditioned_provider_problem_ref_not_unique")
        # The profile is reusable across root derivations. Only the actual
        # family knows the concrete subject the provider may answer for.
        bindings[subject_ref] = (
            selection_ref,
            dataclasses.replace(profile, bound_subject_ref=subject_ref),
        )
    if len(bindings) != len(children):
        raise ValueError("child_conditioned_provider_binding_family_incomplete")
    return bindings


def _complete_child_conditioned_provider_request(
    *,
    subject_ref: str,
    request: dict[str, Any],
    raw_request: bytes,
    compiled_problem_ref: str | None,
    parent_completion: Callable[..., dict[str, Any]],
    child_profiles_by_problem_ref: Mapping[str, tuple[str, Any]],
    child_keys: Collection[str],
) -> dict[str, Any]:
    """Route one canonical child subject to its exact selected profile."""
    if subject_ref != compiled_problem_ref:
        raise ValueError("child_conditioned_provider_subject_not_admitted")
    child_entry = child_profiles_by_problem_ref.get(subject_ref)
    if child_entry is None:
        return parent_completion(
            request,
            raw_request=raw_request,
            compiled_problem_ref=compiled_problem_ref,
        )
    child_key, child_profile = child_entry
    if child_key not in set(child_keys) or child_profile.profile_selection_ref != child_key:
        raise ValueError("child_conditioned_provider_selection_not_admitted")
    return child_profile.completion(
        request,
        raw_request=raw_request,
        compiled_problem_ref=compiled_problem_ref,
    )


def _generic_profile_for_selection(
    *,
    tmp_path: Path,
    source_root: Path | None = None,
    base_profile: Any,
    base_declaration: Any,
    profile_id: str,
    profile_selection_ref: str,
    profile_selection_kind: str,
    target_world_slot: str,
    operator_kind: str,
    store: Any,
    substrate_registry_ref: Any,
    selected_skg_source: ControlledSKGSourceSelection,
    tenant_id: str,
    cell_id: str,
    candidate_scm_overrides: dict[str, float] | None = None,
    include_cyclic_ncm_alternative: bool = False,
    supported_ncm_alternative_order: Literal["declared_first", "alternative_first"] | None = None,
    component_rule_spec: dict[str, Any] | None = None,
):
    """Build a profile from declared models, retaining every chosen CAS alternative."""
    from polisyos.core.artifacts import ensure_ir_artifact_store
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.core.security.tenant_context import tenant_scope
    from polisyos.ir.analytics.ncm import (
        candidate_ncm_spec_from_declaration,
        persist_ncm_spec,
    )
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateScenarioDecimalSetToRuleV2,
        CandidateScenarioSetToRule,
        CandidateSimulationScenarioProfile,
        candidate_simulation_profile_ref,
    )
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleN5RequestProfileV1,
        GenericCycleN5RequestProfileV2,
        GenericCycleN5RequestProfileV3,
        GenericCycleSimulationProfileV1,
    )
    from polisyos.runtime.quality.world_model_record import (
        derive_candidate_scenario_world_model_record,
        load_world_model_record,
        persist_world_model_record,
    )

    overrides = (
        {}
        if candidate_scm_overrides is None
        else _validated_candidate_scm_overrides(candidate_scm_overrides)
    )
    outcome_variable = base_declaration.outcome_variable
    baseline_state = _selected_child_n5_baseline(
        base_profile.n5.baseline_state,
        target_world_slot=target_world_slot,
        outcome_variable=outcome_variable,
        overrides=overrides,
    )
    selected_target = next(
        (
            slot
            for slot in base_profile.context_inputs.world_model_record.policy_slot_map
            if slot.slot_id == target_world_slot
        ),
        None,
    )
    target_unit_id = (
        selected_target.unit
        if selected_target is not None and selected_target.unit is not None
        else base_profile.rule.unit_id
    )
    rule = CandidateScenarioSetToRule(
        operator_kind=operator_kind,
        parameter_id="controlled_value",
        target_world_slot=target_world_slot,
        unit_id=target_unit_id,
        minimum=base_profile.rule.minimum,
        maximum=base_profile.rule.maximum,
    )
    candidate_n5 = base_profile.n5.model_copy(update={"baseline_state": baseline_state})
    candidate_fields = base_profile.model_dump(mode="python", exclude={"content_hash"})
    candidate_fields.update(
        {
            "profile_id": "v6-synthetic-model-" + profile_id,
            "profile_selection_ref": profile_selection_ref,
            "context_inputs": base_profile.context_inputs,
            "rule": rule,
            "n5": candidate_n5,
        }
    )
    synthetic_profile = _hashed_model(
        CandidateSimulationScenarioProfile,
        candidate_fields,
        hash_fn=gy_content_hash,
    )
    declaration_fields = base_declaration.model_dump(mode="python", exclude={"content_hash"})
    declaration_fields.update(
        {
            "profile_config_ref": candidate_simulation_profile_ref(synthetic_profile),
            "profile_content_hash": synthetic_profile.content_hash,
            "profile_selection_ref": profile_selection_ref,
            "target_world_slot": target_world_slot,
            "target_unit_id": synthetic_profile.rule.unit_id,
            "target_baseline": baseline_state[target_world_slot],
            "outcome_baseline": baseline_state[outcome_variable],
        }
    )
    for field_name in ("outcome_per_target_unit", "outcome_noise_stddev"):
        if field_name in overrides:
            declaration_fields[field_name] = overrides[field_name]
    declaration = _hashed_model(
        type(base_declaration),
        declaration_fields,
        hash_fn=gy_content_hash,
    )
    if supported_ncm_alternative_order is not None and include_cyclic_ncm_alternative:
        raise ValueError("controlled_generic_ncm_alternative_modes_conflict")
    if supported_ncm_alternative_order is not None and (
        type(supported_ncm_alternative_order) is not str
        or supported_ncm_alternative_order not in {"declared_first", "alternative_first"}
    ):
        raise ValueError("controlled_generic_supported_ncm_order_invalid")

    ncm = candidate_ncm_spec_from_declaration(declaration)
    _require_child_ncm_scope(
        ncm,
        target_world_slot=target_world_slot,
        outcome_variable=outcome_variable,
    )
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        if supported_ncm_alternative_order is not None:
            # These two explicit candidate assumptions share target, outcome,
            # baseline, units and intervention request. Only the declared
            # affine slope differs; neither model is empirically grounded.
            alternative_fields = declaration.model_dump(mode="python", exclude={"content_hash"})
            alternative_fields["outcome_per_target_unit"] = (
                declaration.outcome_per_target_unit * 1.5
            )
            alternative_declaration = _hashed_model(
                type(declaration), alternative_fields, hash_fn=gy_content_hash
            )
            alternative_ncm = candidate_ncm_spec_from_declaration(alternative_declaration)
            _require_child_ncm_scope(
                alternative_ncm,
                target_world_slot=target_world_slot,
                outcome_variable=outcome_variable,
            )
            declared_ref = persist_ncm_spec(ensure_ir_artifact_store(store), ncm)
            declared_ref = ArtifactRef.model_validate(declared_ref.model_dump(mode="python"))
            alternative_ref = persist_ncm_spec(ensure_ir_artifact_store(store), alternative_ncm)
            alternative_ref = ArtifactRef.model_validate(alternative_ref.model_dump(mode="python"))
            if supported_ncm_alternative_order == "alternative_first":
                declaration = alternative_declaration
                ncm = alternative_ncm
                ncm_ref = alternative_ref
                ncm_plan_refs = (alternative_ref, declared_ref)
            else:
                ncm_ref = declared_ref
                ncm_plan_refs = (declared_ref, alternative_ref)
        else:
            ncm_ref = persist_ncm_spec(ensure_ir_artifact_store(store), ncm)
            ncm_ref = ArtifactRef.model_validate(ncm_ref.model_dump(mode="python"))
            ncm_plan_refs = (ncm_ref,)
            if include_cyclic_ncm_alternative:
                # A real competing model has an outcome→target feedback edge in
                # addition to the target→outcome edge. Normal Horizon eligibility,
                # not this producer, must reject its unsupported cyclic contour.
                cyclic_fields = ncm.model_dump(mode="python")
                cyclic_fields.update(
                    {
                        "is_acyclic": False,
                        "scm_spec": None,
                        "fit_method": "declared_candidate_feedback_alternative",
                        "structural_equations": [
                            equation.model_copy(
                                update={
                                    "parents": [outcome_variable],
                                    "equation_params": {
                                        **equation.equation_params,
                                        "coefficients": {outcome_variable: 0.1},
                                    },
                                    "is_recursive": False,
                                }
                            )
                            if equation.variable == target_world_slot
                            else equation.model_copy(update={"is_recursive": False})
                            for equation in ncm.structural_equations
                        ],
                    }
                )
                cyclic = type(ncm).model_validate(cyclic_fields)
                cyclic_ref = persist_ncm_spec(ensure_ir_artifact_store(store), cyclic)
                ncm_plan_refs = (
                    ArtifactRef.model_validate(cyclic_ref.model_dump(mode="python")),
                    ncm_ref,
                )

    base_context_inputs = base_profile.context_inputs
    base_world = base_context_inputs.world_model_record
    materialized_base_world = _materialize_controlled_world_model_record(
        source_world_model_record=base_world,
        artifact_store=store,
        tmp_path=tmp_path,
        source_root=source_root,
        substrate_registry=base_context_inputs.substrate_registry,
        selected_registry_entry_hashes=base_context_inputs.selected_registry_entry_hashes,
        substrate_registry_ref=substrate_registry_ref,
        policy_slot_ids=tuple(
            dict.fromkeys(
                [item.slot_id for item in base_world.policy_slot_map]
                + [target_world_slot, outcome_variable]
            )
        ),
        selected_skg_source=selected_skg_source,
        tenant_id=tenant_id,
        cell_id=cell_id,
        ncm_view_refs=ncm_plan_refs,
        candidate_baseline_state=candidate_n5.baseline_state,
        candidate_outcome_state_paths=_controlled_direct_ncm_outcome_state_paths(outcome_variable),
        candidate_model_unit_ids={
            target_world_slot: declaration.target_unit_id,
            outcome_variable: declaration.outcome_unit_id,
        },
    )
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        world = derive_candidate_scenario_world_model_record(
            materialized_base_world,
            ncm_artifact_ref=ncm_ref,
            declaration_content_hash=declaration.content_hash,
            substrate_registry_view_ref=substrate_registry_ref,
        )
        world_ref = persist_world_model_record(store, world, return_selected_profile=True)
        world_ref = ArtifactRef.model_validate(world_ref.model_dump(mode="python"))
        if load_world_model_record(store, world_ref) != world:
            raise ValueError("controlled_generic_profile_wmr_readback_mismatch")

    context_inputs = base_context_inputs.model_copy(update={"world_model_record": world})
    n5_fields = {
        "budget_ref": base_profile.n5.budget_ref,
        "horizon": base_profile.n5.horizon,
        "baseline_state": baseline_state,
        "comparator_refs": base_profile.n5.comparator_refs,
        "seed": base_profile.n5.seed,
        "replications": base_profile.n5.replications,
    }
    if component_rule_spec is not None:
        component_rule = CandidateScenarioDecimalSetToRuleV2(
            operator_kind=operator_kind,
            target_world_slot=target_world_slot,
            unit_id=target_unit_id,
            **component_rule_spec,
        )
        generic_n5 = GenericCycleN5RequestProfileV3(
            **n5_fields, ncm_plan_refs=ncm_plan_refs, component_rules=(component_rule,)
        )
    else:
        generic_n5 = (
            GenericCycleN5RequestProfileV2(**n5_fields, ncm_plan_refs=ncm_plan_refs)
            if include_cyclic_ncm_alternative or supported_ncm_alternative_order is not None
            else GenericCycleN5RequestProfileV1(**n5_fields)
        )
    profile_fields = {
        "profile_id": profile_id,
        "profile_selection_ref": profile_selection_ref,
        "profile_selection_kind": profile_selection_kind,
        "world_model_record_ref": world_ref,
        "substrate_registry_ref": substrate_registry_ref,
        "selected_ncm_ref": ncm_ref,
        "context_inputs": context_inputs,
        "n5": generic_n5,
        "limitations": (
            "controlled_inputs_only",
            "currentness_not_established",
            "n5_simulation_not_world_evidence",
            "n9_not_admitted",
            "s8_blocked",
            "source_truth_not_established",
        ),
    }
    return _hashed_model(
        GenericCycleSimulationProfileV1,
        profile_fields,
        hash_fn=gy_content_hash,
    )


def _declared_additive_joint_root_fields(
    *,
    root_fields: dict[str, Any],
    child_profiles: tuple[Any, ...],
    store: Any,
    selected_skg_source: ControlledSKGSourceSelection,
    tmp_path: Path,
    source_root: Path | None,
    tenant_id: str,
    cell_id: str,
    numeric_model: Literal["additive", "cubic_binary64"] = "additive",
) -> dict[str, Any]:
    """Declare one controlled candidate fixture SCM over the exact component slots.

    The default additive mode retains the existing fixture equation. The
    opt-in cubic mode uses the exact three configured source parameters and an
    explicitly synthetic polynomial; neither mode infers child effects,
    empirical calibration, coupling, or child-to-parent refinement.
    """
    from polisyos.core.artifacts import ArtifactRef, ensure_ir_artifact_store
    from polisyos.ir.analytics.ncm import (
        ExogenousSpec,
        NCMSpec,
        StructuralEquation,
        persist_ncm_spec,
    )
    from polisyos.runtime.quality.generic_simulation_admission import GenericCycleN5RequestProfileV3
    from polisyos.runtime.quality.joint_simulation_horizon import (
        NCMConditionalComparatorProfile,
    )
    from polisyos.runtime.quality.world_model_record import world_model_artifact_views

    if numeric_model not in {"additive", "cubic_binary64"}:
        raise ValueError("controlled_joint_numeric_model_invalid")
    first = child_profiles[0]
    rules = tuple(rule for profile in child_profiles for rule in profile.n5.component_rules)
    targets = tuple(rule.target_world_slot for rule in rules)
    if len(targets) != len(set(targets)):
        raise ValueError("controlled_joint_target_not_unique")
    if numeric_model == "cubic_binary64" and (
        len(rules) != 3 or len(targets) != 3 or len(first.n5.horizon.steps()) != 1
    ):
        raise ValueError("controlled_joint_cubic_profile_requires_three_one_step_components")
    source_model = first.context_inputs.world_model_record
    # Child profiles retain the original candidate baseline plus their own target.
    # The declared model outcome is the common variable selected in every child.
    all_target_slots = {rule.target_world_slot for rule in rules}
    outcome_candidates = (
        set.intersection(*(set(profile.n5.baseline_state) for profile in child_profiles))
        - all_target_slots
    )
    if len(outcome_candidates) != 1:
        raise ValueError("controlled_joint_outcome_not_unique")
    outcome = next(iter(outcome_candidates))
    baseline = dict.fromkeys(targets, 0.0)
    baseline[outcome] = float(first.n5.baseline_state[outcome])
    engine_variable_map: dict[str, str] = {}
    model_targets = targets
    model_outcome = outcome
    if numeric_model == "cubic_binary64":
        engine_variable_map = {target: f"input_{index}" for index, target in enumerate(targets)}
        engine_variable_map[outcome] = "response"
        model_targets = tuple(engine_variable_map[target] for target in targets)
        model_outcome = "response"
    ncm = NCMSpec(
        endogenous_vars=[*model_targets, model_outcome],
        exogenous_specs=[
            ExogenousSpec(
                variable=f"U_{variable}",
                associated_endogenous=variable,
                distribution_params={
                    "mean": 0.0,
                    "std": 0.01 if variable == model_outcome else 0.0,
                },
            )
            for variable in (*model_targets, model_outcome)
        ],
        structural_equations=[
            StructuralEquation(
                variable=variable,
                exogenous=f"U_{variable}",
                equation_type="linear",
                equation_params={"intercept": 0.0, "coefficients": {}},
            )
            for variable in model_targets
        ]
        + [
            StructuralEquation(
                variable=model_outcome,
                parents=list(model_targets),
                exogenous=f"U_{model_outcome}",
                equation_type=("nonlinear" if numeric_model == "cubic_binary64" else "linear"),
                equation_params=(
                    {"noise_expression": "u + 8 * input_0 * input_1 * input_2"}
                    if numeric_model == "cubic_binary64"
                    else {
                        "intercept": baseline[outcome],
                        "coefficients": dict.fromkeys(targets, 0.5),
                    }
                ),
            )
        ],
        is_acyclic=True,
        fit_method=(
            "declared_cubic_joint_candidate_fixture_not_empirical"
            if numeric_model == "cubic_binary64"
            else "declared_additive_joint_candidate_fixture_not_empirical"
        ),
    )
    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        ncm_ref = ArtifactRef.model_validate(
            persist_ncm_spec(ensure_ir_artifact_store(store), ncm).model_dump(mode="python")
        )
    views = world_model_artifact_views(source_model)
    units = {slot.slot_id: slot.unit for slot in source_model.policy_slot_map}
    declared_units = {rule.target_world_slot: rule.unit_id for rule in rules}
    declared_units[outcome] = units[outcome]
    if numeric_model == "cubic_binary64" and (
        not isinstance(units[outcome], str) or not units[outcome].strip()
    ):
        raise ValueError("controlled_joint_cubic_outcome_unit_missing")
    built = _materialize_controlled_world_model_build(
        source_world_model_record=source_model,
        artifact_store=store,
        tmp_path=tmp_path / "declared-joint-model",
        source_root=source_root,
        substrate_registry=first.context_inputs.substrate_registry,
        selected_registry_entry_hashes=first.context_inputs.selected_registry_entry_hashes,
        substrate_registry_ref=views.substrate_registry_ref,
        policy_slot_ids=tuple(
            dict.fromkeys(
                [*(slot.slot_id for slot in source_model.policy_slot_map), *targets, outcome]
            )
        ),
        selected_skg_source=selected_skg_source,
        tenant_id=tenant_id,
        cell_id=cell_id,
        ncm_view_refs=(ncm_ref,),
        candidate_baseline_state=baseline,
        candidate_outcome_state_paths=_controlled_direct_ncm_outcome_state_paths(outcome),
        candidate_model_unit_ids=declared_units,
    )
    n5_fields = first.n5.model_dump(
        mode="python", exclude={"schema_version", "component_rules", "ncm_plan_refs"}
    )
    n5_fields["baseline_state"] = baseline
    if numeric_model == "cubic_binary64":
        n5_fields.update(
            {
                "evidence_state": dict(baseline),
                "comparator_profile": NCMConditionalComparatorProfile(
                    outcome_units={outcome: units[outcome]}
                ),
                "engine_variable_map": engine_variable_map,
            }
        )
    return {
        **root_fields,
        "world_model_record_ref": built.record_ref,
        "selected_ncm_ref": ncm_ref,
        "context_inputs": first.context_inputs.model_copy(
            update={"world_model_record": built.record}
        ),
        "n5": GenericCycleN5RequestProfileV3(
            **n5_fields, ncm_plan_refs=(ncm_ref,), component_rules=rules
        ),
    }


def _declared_generic_component_knobs(recording_mode: str) -> dict[str, dict[str, object]]:
    """Declare bounded candidate fixture domains in the existing L6 source owner."""
    if recording_mode == "served_wdi_global_scalar":
        return {
            "budget_allocation_multiplier": {
                "default": 1.0,
                "type": "float",
                "min": 1.0,
                "max": 2.0,
                "mechanism_id": "budget_allocation_multiplier",
                "param_path": "params.multiplier",
            }
        }
    knobs = {
        "budget_allocation_multiplier": {
            "default": 1.0,
            "type": "float",
            "min": 0.0,
            "max": 2.0,
            "mechanism_id": "budget_allocation_multiplier",
            "param_path": "params.multiplier",
        },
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
    }
    return (
        {"tax_relief_rate": knobs["tax_relief_rate"]}
        if recording_mode == "served_tax_global_scalar"
        else knobs
    )


def _declared_fiscal_tax_problem(
    problem: Any,
    *,
    prior_balance_candidate_input: bool = False,
    fiscal_comparison_candidate_input: bool = False,
) -> Any:
    """Declare a second scalar question with compatible source/target units."""
    if (
        type(prior_balance_candidate_input) is not bool
        or type(fiscal_comparison_candidate_input) is not bool
    ):
        raise TypeError("served_fiscal_prior_balance_selector_invalid")
    if fiscal_comparison_candidate_input and not prior_balance_candidate_input:
        raise ValueError("served_fiscal_comparison_requires_prior_balance_input")
    payload = problem.model_dump(mode="json")
    raw_request = _FISCAL_TAX_SCOPE_SOURCE + " " + _FISCAL_TAX_CANDIDATE_SOURCE
    if prior_balance_candidate_input:
        raw_request = f"{raw_request} {_FISCAL_PRIOR_BALANCE_CANDIDATE_SOURCE}"
        if fiscal_comparison_candidate_input:
            raw_request = (
                f"{raw_request} Also retain Germany's general government fiscal balance as a "
                "separate prior observation for 2023; use the 2023 observation time, annual "
                "frequency, calendar-year period, USD, and country scope."
            )
        evidence = payload.get("evidence_acquisition_needs")
        needs = evidence.get("needs") if isinstance(evidence, dict) else None
        if not isinstance(needs, list):
            raise ValueError("served_fiscal_evidence_need_owner_missing")
        if any(
            isinstance(item, dict) and item.get("need_id") == "prior_balance_observation"
            for item in needs
        ):
            raise ValueError("served_fiscal_prior_balance_need_already_declared")
        needs.append(
            {
                "need_id": "prior_balance_observation",
                "question": ("What was Ukraine's general government fiscal balance in 2023?"),
                "required_for": "candidate fiscal measurement input",
                "status": "required",
            }
        )
        if fiscal_comparison_candidate_input:
            if any(
                isinstance(item, dict) and item.get("need_id") == "comparison_balance_observation"
                for item in needs
            ):
                raise ValueError("served_fiscal_comparison_need_already_declared")
            needs.append(
                {
                    "need_id": "comparison_balance_observation",
                    "question": "What was Germany's general government fiscal balance in 2023?",
                    "required_for": "candidate fiscal measurement input",
                    "status": "required",
                }
            )
        payload["evidence_acquisition_needs"] = {"needs": needs}
    payload.update(
        {
            "problem_statement": "Assess a candidate direct tax-rate setting against fiscal balance.",
            "domain": "fiscal",
            "constraints": [
                {
                    "constraint_id": "fiscal_tax_scope",
                    "description": "Use the requested Ukraine 2024 fiscal direct-set scenario.",
                    "hard": True,
                    "admissibility_basis": "request_text",
                    "source_text": _FISCAL_TAX_SCOPE_SOURCE,
                },
                {
                    "constraint_id": "no_authority_without_a",
                    "description": "Keep the scenario candidate-only.",
                    "hard": True,
                    "admissibility_basis": "request_text",
                    "source_text": _FISCAL_TAX_CANDIDATE_SOURCE,
                },
            ],
            "stakeholders": [
                {
                    "stakeholder_id": "fiscal_analysts",
                    "name": "Ukrainian fiscal analysts",
                    "role": "reviewer",
                }
            ],
            "candidate_lever_space": {
                "allowed_operator_kinds": ["tax_relief_rate"],
                "candidate_levers": [
                    {
                        "lever_id": "fiscal_direct_tax_rate",
                        "operator_kind": "tax_relief_rate",
                        "instrument": "Explicit candidate tax-rate set-to rule",
                        "target_slot": "global.tax_rate",
                    }
                ],
            },
        }
    )
    payload["nl_provenance"].update(
        {
            "raw_request": raw_request,
            "source_surface": "runtime.control.nl_request",
        }
    )
    payload["jurisdiction_time"].update(
        {
            "region": "UKR",
            "valid_time": "2024",
            "as_of": "2024-12-31",
            "policy_time": "2024",
            "data_time": "2024",
        }
    )
    payload["objectives"][0].update(
        {
            "objective_id": "fiscal_balance",
            "description": "Maximize the hypothetical government balance in USD.",
            "metric_id": "fiscal_balance",
            "direction": "maximize",
        }
    )
    payload["outcome_of_interest"].update(
        {
            "target_variable": "government.balance",
            "metric_id": "fiscal_balance",
            "estimand": "Hypothetical effect of a directly set tax rate on government balance.",
            "direction": "maximize",
        }
    )
    return type(problem).model_validate(payload)


def _fiscal_candidate_recording(recording: dict[str, Any]) -> dict[str, Any]:
    """Keep the full proposal set for N4 and select the fiscal lever downstream.

    The historical draft specifies eligibility and duration which its
    formalizer omitted. The global one-point experiment cannot inherit
    those claims, or the critic's verdict on the historical proposal.
    """
    n4_contract._validate_recording_fixture(recording)
    controlled = copy.deepcopy(recording)
    _declare_controlled_draft(recording, controlled, overrides={}, new_scope_review=True)
    _, draft, selected = _source_role_shape_pair(
        recording, controlled, role="draft", payload_key="interventions", payload_type=list
    )
    selected["derived_from_response_hash"] = draft["raw_response_hash"]
    controlled["response"] = copy.deepcopy(selected)
    controlled.update(
        derived_from_recording_id=recording["recording_id"],
        derived_from_content_hash=recording["recording_content_hash"],
        recording_source="synthetic_fiscal_candidates_of_recorded_capture",
        fixture_authority="candidate_only_not_external_evidence",
        critic_provenance="new_synthetic_review_not_historical_critique",
        historical_population_correspondence="not_established",
        historical_duration_correspondence="not_established",
    )
    basis = {
        "parent": recording["recording_content_hash"],
        "source": controlled["recording_source"],
        "responses": [row.get("raw_response_hash") for row in controlled["responses"]],
    }
    fixture_id = "synthetic_fiscal_" + gy_content_hash(basis).removeprefix("sha256:")[:20]
    controlled.update(recording_id=fixture_id, fixture_id=fixture_id)
    controlled["recording_content_hash"] = gy_content_hash(
        {key: value for key, value in controlled.items() if key != "recording_content_hash"}
    )
    n4_contract._validate_recording_fixture(controlled)
    return controlled


def _n7_project_source_action_recording(
    recording: dict[str, Any],
    *,
    problem: Any,
    operator_kind: str,
    target_world_slot: str,
    include_declared_bounds: bool = False,
    bind_review_at_request: bool = False,
) -> dict[str, Any]:
    """Derive a synthetic single-lever replay input, optionally varying its rate.

    The source recording remains untouched. The projected draft declares its
    action values before replay, and each captured formalizer response is
    projected to that same action set.
    """
    from tools.quality.validation import (
        check_layer3_gy_design_generation_contract as n4_contract,
    )

    if (
        type(operator_kind) is not str
        or not operator_kind
        or type(target_world_slot) is not str
        or not target_world_slot
    ):
        raise TypeError("n7_source_action_projection_selector_invalid")
    declared = [
        lever
        for lever in problem.candidate_lever_space.candidate_levers
        if lever.operator_kind == operator_kind and lever.target_slot == target_world_slot
    ]
    if len(declared) != 1:
        raise ValueError("n7_source_action_projection_undeclared_lever")
    n4_contract._validate_recording_fixture(recording)
    source_rows = recording.get("responses")
    if not isinstance(source_rows, list):
        raise ValueError("n7_source_action_projection_source_responses_missing")
    draft_response_index, source_draft_response, _ = _source_role_shape_pair(
        recording,
        copy.deepcopy(recording),
        role="draft",
        payload_key="interventions",
        payload_type=list,
    )
    _source_draft, source_draft_payload = _recording_response_payload(
        source_rows, draft_response_index, expected_role="draft"
    )
    source_draft_actions = source_draft_payload.get("interventions")
    if not isinstance(source_draft_actions, list):
        raise ValueError("n7_source_action_projection_draft_missing")
    source_declared_actions = [
        row
        for row in source_draft_actions
        if isinstance(row, dict)
        and row.get("mechanism_type") == operator_kind
        and isinstance(row.get("parameters"), dict)
        and row["parameters"].get("target_world_slot") == target_world_slot
    ]
    if len(source_declared_actions) != 1:
        raise ValueError("n7_source_action_projection_draft_owner_unsupported")
    source_declared_parameters = source_declared_actions[0].get("parameters")
    if not isinstance(source_declared_parameters, dict):
        raise ValueError("n7_source_action_projection_draft_parameters_missing")
    selected_rows: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    for index, row in enumerate(source_rows):
        if (
            not isinstance(row, dict)
            or row.get("role") != "formalizer"
            or row.get("status") != "success"
        ):
            continue
        raw = row.get("raw_response")
        if not isinstance(raw, str) or row.get("raw_response_hash") != gy_content_hash(raw):
            raise ValueError("n7_source_action_projection_source_response_unbound")
        try:
            payload = extract_llm_json_object(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(payload.get("policy_spec"), dict):
            selected_rows.append((index, row, payload))
    if not selected_rows:
        raise ValueError("n7_source_action_projection_formalizer_missing")

    def numeric_text(value: object) -> str:
        """Normalize one declared finite numeric fixture value."""
        try:
            number = Decimal(str(value))
        except (ArithmeticError, ValueError) as exc:
            raise ValueError("n7_source_action_projection_numeric_declaration_invalid") from exc
        if not number.is_finite():
            raise ValueError("n7_source_action_projection_numeric_declaration_invalid")
        return format(number.normalize(), "f")

    default_parameter_path: str | None = None
    default_parameter_value: str | None = None
    selected_parameter_bounds: tuple[str, str] | None = None
    prepared_rows: list[
        tuple[int, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]
    ] = []
    for response_index, source_response, source_payload in selected_rows:
        policy_spec = source_payload["policy_spec"]
        interventions = policy_spec.get("interventions")
        parameters = policy_spec.get("parameters")
        if not isinstance(interventions, list) or not isinstance(parameters, list):
            raise ValueError("n7_source_action_projection_policy_spec_invalid")
        matching_actions = [
            action
            for action in interventions
            if isinstance(action, dict)
            and action.get("kind") == operator_kind
            and isinstance(action.get("params"), dict)
            and action["params"].get("target_world_slot") == target_world_slot
        ]
        if len(matching_actions) != 1:
            raise ValueError("n7_source_action_projection_action_not_unique")
        selected_action = matching_actions[0]
        intervention_id = selected_action.get("intervention_id")
        if not isinstance(intervention_id, str) or not intervention_id:
            raise ValueError("n7_source_action_projection_intervention_id_missing")
        action_parameters = [
            row
            for row in parameters
            if isinstance(row, dict) and row.get("intervention_id") == intervention_id
        ]
        declared_matches = [
            row
            for row in action_parameters
            if isinstance(row.get("param_path"), str)
            and row["param_path"] in source_declared_parameters
        ]
        if default_parameter_path is None:
            if len(declared_matches) != 1:
                raise ValueError("n7_source_action_projection_parameter_not_unique")
            default_parameter_path = str(declared_matches[0]["param_path"])
            default_parameter_value = numeric_text(
                source_declared_parameters[default_parameter_path]
            )
        matching_parameters = [
            row for row in action_parameters if row.get("param_path") == default_parameter_path
        ]
        if len(matching_parameters) != 1 or default_parameter_value is None:
            raise ValueError("n7_source_action_projection_parameter_not_unique")
        parameter = matching_parameters[0]
        if (
            numeric_text(selected_action["params"].get(default_parameter_path))
            != default_parameter_value
            or numeric_text(parameter.get("default_value")) != default_parameter_value
        ):
            raise ValueError("n7_source_action_projection_declared_default_mismatch")
        if include_declared_bounds:
            bounds = (
                numeric_text(parameter.get("min_value")),
                numeric_text(parameter.get("max_value")),
            )
            if selected_parameter_bounds is None:
                selected_parameter_bounds = bounds
            elif bounds != selected_parameter_bounds:
                raise ValueError("n7_source_action_projection_declared_bounds_mismatch")
        prepared_rows.append(
            (response_index, source_response, source_payload, selected_action, parameter)
        )

    if default_parameter_path is None or default_parameter_value is None:
        raise ValueError("n7_source_action_projection_parameter_not_unique")
    if include_declared_bounds:
        if selected_parameter_bounds is None:
            raise ValueError("n7_source_action_projection_declared_bounds_missing")
        minimum, maximum = selected_parameter_bounds
        if not Decimal(minimum) < Decimal(default_parameter_value) < Decimal(maximum):
            raise ValueError("n7_source_action_projection_declared_bounds_invalid")
        draft_values = (default_parameter_value, minimum, maximum)
    else:
        draft_values = (default_parameter_value,)

    projected = copy.deepcopy(recording)
    _declare_controlled_draft(recording, projected, overrides={})
    _draft_response, draft_payload = _recording_response_payload(
        projected["responses"], draft_response_index, expected_role="draft"
    )
    (declared_action,) = (
        row
        for row in draft_payload["interventions"]
        if row["mechanism_type"] == operator_kind
        and row["parameters"].get("target_world_slot") == target_world_slot
    )
    draft_payload["problem_frame_ref"] = problem.design_problem_id
    draft_payload["interventions"] = [
        {
            "name": f"declared_{operator_kind}_{index + 1}",
            "description": "Candidate-only input declared for this replay.",
            "mechanism_type": operator_kind,
            "parameters": {
                **copy.deepcopy(declared_action["parameters"]),
                default_parameter_path: value,
            },
        }
        for index, value in enumerate(draft_values)
    ]
    _replace_recording_response_payload(
        projected, response_index=draft_response_index, payload=draft_payload
    )
    projected_draft = projected["responses"][draft_response_index]
    projected_draft["derived_from_response_hash"] = source_draft_response["raw_response_hash"]
    projected_draft_response_hash = str(projected_draft["raw_response_hash"])

    projected_response_lineage: list[dict[str, str]] = []
    for (
        response_index,
        source_response,
        source_payload,
        source_action,
        source_parameter,
    ) in prepared_rows:
        policy_spec = source_payload["policy_spec"]
        selected_action = copy.deepcopy(source_action)
        intervention_id = selected_action.get("intervention_id")
        parameter = copy.deepcopy(source_parameter)
        selected_action["params"][default_parameter_path] = default_parameter_value
        parameter["default_value"] = default_parameter_value
        projected_payload = copy.deepcopy(source_payload)
        projected_policy = copy.deepcopy(policy_spec)
        projected_policy["interventions"] = [copy.deepcopy(selected_action)]
        projected_policy["parameters"] = [copy.deepcopy(parameter)]
        if include_declared_bounds:
            # N4 evaluates each action as a separate shadow candidate. This
            # local sensitivity fixture is not a combined executable policy
            # or a claim of three independently observed model proposals.
            if selected_parameter_bounds is None:
                raise ValueError("n7_source_action_projection_declared_bounds_missing")
            for field, value in zip(
                ("min_value", "max_value"), selected_parameter_bounds, strict=True
            ):
                action = copy.deepcopy(selected_action)
                variant = copy.deepcopy(parameter)
                action_id = f"{intervention_id}_{field}"
                action["intervention_id"] = action_id
                action["params"][default_parameter_path] = value
                variant["intervention_id"] = action_id
                variant["param_id"] = f"{parameter['param_id']}_{field}"
                variant["default_value"] = value
                projected_policy["interventions"].append(action)
                projected_policy["parameters"].append(variant)
        projected_payload["policy_spec"] = projected_policy
        source_response_hash = str(source_response["raw_response_hash"])
        projected_response = projected["responses"][response_index]
        if not isinstance(projected_response, dict):
            raise ValueError("n7_source_action_projection_selected_response_invalid")
        projected_response["derived_from_response_hash"] = source_response_hash
        projected_response["source_action_intervention_id"] = intervention_id
        _replace_recording_response_payload(
            projected, response_index=response_index, payload=projected_payload
        )
        projected_response_lineage.append(
            {
                "source_response_hash": source_response_hash,
                "source_intervention_id": intervention_id,
            }
        )

    source_recording_id = str(recording["recording_id"])
    source_recording_hash = str(recording["recording_content_hash"])
    source_draft_response_hash = str(source_draft_response["raw_response_hash"])
    projection_basis = {
        "schema_version": "policyos.test.n7_source_action_projection.v1",
        "source_recording_id": source_recording_id,
        "source_recording_content_hash": source_recording_hash,
        "source_draft_response_hash": source_draft_response_hash,
        "projected_draft_response_hash": projected_draft_response_hash,
        "source_formalizer_responses": projected_response_lineage,
        "rate_fields": (
            ["default_value", "min_value", "max_value"]
            if include_declared_bounds
            else ["default_value"]
        ),
        "operator_kind": operator_kind,
        "target_world_slot": target_world_slot,
    }
    # The scope and the action count changed. Bind a new objection to
    # the final projected bundle, even for direct recorded replay.
    formalizer_idx, _, _ = _source_role_shape_pair(
        recording, projected, role="formalizer", payload_key="policy_spec", payload_type=dict
    )
    _, reviewed = _recording_response_payload(
        projected["responses"], formalizer_idx, expected_role="formalizer"
    )
    critic_idx, old_critic, critic = _source_role_shape_pair(
        recording, projected, role="critic", payload_key="issues", payload_type=list
    )
    critic["derived_from_response_hash"] = old_critic["raw_response_hash"]
    warning = "Historical eligibility and duration are unverified for this global experiment."
    # A direct replay has one known frame. The served child has its own
    # frame and bundle, verified by the synthetic provider at request time.
    review_subject = (
        {"report_id": _SYNTHETIC_SCOPE_REVIEW_ID}
        if bind_review_at_request
        else {
            "report_id": "synthetic-n7-fiscal-review",
            "ir_ref": _reviewed_formalizer_payload_ref(reviewed),
            "problem_frame_ref": problem.design_problem_id,
        }
    )
    projection_basis["synthetic_critic_hash"] = _replace_recording_response_payload(
        projected,
        response_index=critic_idx,
        payload={
            **review_subject,
            "verdict": "NEEDS_REVISION",
            "issues": [
                {
                    "issue_id": "unverified_fiscal_scope",
                    "category": "alignment",
                    "severity": "warning",
                    "message": warning,
                    "location": "policy_spec.interventions",
                    "suggestion": "Resolve the scope independently before use.",
                }
            ],
            "reflexion_hint": warning,
        },
    )
    projected.update(
        fixture_authority="candidate_only_not_external_evidence",
        critic_provenance="new_synthetic_review_not_historical_critique",
        historical_population_correspondence="not_established",
        historical_duration_correspondence="not_established",
    )
    projection_ref = gy_content_hash(projection_basis)
    fixture_id = "synthetic_n7_action_projection_" + projection_ref.removeprefix("sha256:")[:20]
    projected.update(
        {
            "fixture_id": fixture_id,
            "recording_id": fixture_id,
            "recording_source": "synthetic_source_action_projection_of_recorded_capture",
            "derived_from_recording_id": source_recording_id,
            "derived_from_content_hash": source_recording_hash,
            "source_action_projection": {
                **projection_basis,
                "projection_ref": projection_ref,
            },
        }
    )
    projected["recording_content_hash"] = gy_content_hash(
        {key: value for key, value in projected.items() if key != "recording_content_hash"}
    )
    n4_contract._validate_recording_fixture(projected)
    return projected


async def prepare_generic_n4_served_replay(
    *,
    tmp_path: Path,
    controlled_candidate_gateway: Any,
    monkeypatch: Any,
    tenant_id: str,
    cell_id: str,
    recording_id: str = _RECORDING_ID,
    child_count: int = 2,
    recording_mode: Literal[
        "controlled_overlay",
        "original_second_capture",
        "scoped_second_capture",
        "synthetic_n5_explicit_scope_capture",
        "served_wdi_global_scalar",
        "served_tax_global_scalar",
    ] = "controlled_overlay",
    declared_component_scopes: bool = False,
    runtime_api_context: Any | None = None,
    catalog_serving_source: CatalogServingSourcePaths | None = None,
    catalog_source_selection: CatalogServingSourceSelection | None = None,
    runtime_hints_overlay: Mapping[str, object] | None = None,
    compiler_reply_factory: Callable[[Mapping[str, object]], Mapping[str, object]] | None = None,
    phase_callback: Any | None = None,
    candidate_scm_overrides_by_child_index: dict[int, dict[str, float]] | None = None,
    source_root: Path | None = None,
    selected_skg_source_override: ControlledSKGSourceSelection | None = None,
    grounding_only_empty_source: bool = False,
    include_cyclic_ncm_alternative: bool = False,
    supported_ncm_alternative_order: Literal["declared_first", "alternative_first"] | None = None,
    materialize_source_parameters: bool = False,
    joint_numeric_model: Literal["additive", "cubic_binary64"] = "additive",
    synthetic_settled_provider: bool = False,
    preapprove_compiler_scope_before_request: bool = False,
    source_action_projection: Literal["declared_tax_rate_action"] | None = None,
    condition_synthetic_provider_on_child_sources: bool = False,
    raw_request_override: str | None = None,
    wdi_candidate_only_source_text_override: str | None = None,
    fiscal_prior_balance_candidate_input: bool = False,
    fiscal_comparison_candidate_input: bool = False,
) -> PreparedGenericN4ServedReplay | PreparedGenericN4GroundingProbe:
    """Derive a source-bound N4 child family and all typed profiles for a served app.

    Controlled-overlay mode retains the existing altered-fixture controls. The
    served-tax mode declares a second fiscal direct tax-rate question with ratio
    target units and a ``government.balance`` USD outcome. The older served-WDI
    mode remains its separately bounded fixture, not the direct-set tax witness.
    The original-second-capture mode leaves its pinned source bytes unchanged and
    preserves all three dispositions under the min-three diversity gate. Historical
    parent scope remains not established; no mode establishes institutional
    authority, authenticity, or currentness.

    The controlled two-child scope profile declares each action's grammar scope
    in both formalizer responses, before the configured N4 producer runs.
    Opt-in compiler preapproval binds the provider to this exact served request
    context before any caller can dispatch the worker.
    """
    from polisyos.runtime.http.container import RuntimeContainerOverrides
    from polisyos.runtime.http.dependencies import build_runtime_api_context
    from polisyos.runtime.quality import credal_reference, design_generation
    from polisyos.runtime.quality.credal_reference import (
        credal_reference_data_forge_catalog_source_profile,
        credal_reference_l2_source_profile,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        build_cycle_substrate_context,
        cycle_job_design_problem_ref,
        cycle_job_profile_selection_ref,
        generic_n4_child_profile_selection_ref,
    )
    from polisyos.runtime.quality.design_generation import (
        derive_n4_candidate_child_problems,
    )
    from polisyos.runtime.quality.generation_cycle import N4GenerationPort
    from polisyos.runtime.quality.generic_simulation_admission import (
        GenericCycleSimulationAdmissionOwner,
        GenericCycleSimulationChildSelectionV1,
        GenericCycleSimulationProfileV1,
    )
    from polisyos.runtime.quality.substrate_registry import (
        DEFAULT_L3_LEX_KG_PATH,
        catalog_serving_source_scope,
        persist_substrate_registry,
        run_catalog_source_awaitable,
    )
    from tests._helpers.candidate_cycle_source_profile import (
        bind_candidate_cycle_kref_builder_root,
        build_candidate_cycle_catalog_serving_source,
        candidate_cycle_catalog_source_readback,
        candidate_cycle_kref_source_witness,
        install_candidate_cycle_l6_source_root_reader,
    )
    from tests._helpers.runtime_http import _valid_intake_for_mode

    if any(
        type(value) is not bool
        for value in (
            declared_component_scopes,
            include_cyclic_ncm_alternative,
            materialize_source_parameters,
            synthetic_settled_provider,
            condition_synthetic_provider_on_child_sources,
            fiscal_prior_balance_candidate_input,
            fiscal_comparison_candidate_input,
        )
    ):
        raise TypeError("controlled_generic_ncm_profile_selector_invalid")
    if source_action_projection is not None and (
        type(source_action_projection) is not str
        or source_action_projection != "declared_tax_rate_action"
    ):
        raise ValueError("n7_source_action_projection_selector_invalid")
    if source_action_projection is not None and (
        recording_mode != "served_tax_global_scalar"
        or child_count != 1
        or not synthetic_settled_provider
        or condition_synthetic_provider_on_child_sources
    ):
        raise ValueError("n7_source_action_projection_scope_invalid")
    if fiscal_prior_balance_candidate_input and (
        recording_mode != "served_tax_global_scalar"
        or child_count != 1
        or not materialize_source_parameters
        or not synthetic_settled_provider
        or condition_synthetic_provider_on_child_sources
        or raw_request_override is None
    ):
        raise ValueError("served_fiscal_prior_balance_candidate_scope_invalid")
    if fiscal_comparison_candidate_input and not fiscal_prior_balance_candidate_input:
        raise ValueError("served_fiscal_comparison_requires_prior_balance_input")
    if declared_component_scopes and (recording_mode != "controlled_overlay" or child_count != 2):
        raise ValueError("declared_component_scopes_require_two_child_overlay")
    if supported_ncm_alternative_order is not None and (
        type(supported_ncm_alternative_order) is not str
        or supported_ncm_alternative_order not in {"declared_first", "alternative_first"}
    ):
        raise ValueError("controlled_generic_supported_ncm_order_invalid")
    if supported_ncm_alternative_order is not None and include_cyclic_ncm_alternative:
        raise ValueError("controlled_generic_ncm_alternative_modes_conflict")
    if type(joint_numeric_model) is not str or joint_numeric_model not in {
        "additive",
        "cubic_binary64",
    }:
        raise TypeError("controlled_generic_joint_numeric_model_invalid")
    if joint_numeric_model == "cubic_binary64" and (
        not materialize_source_parameters or child_count != 3
    ):
        raise ValueError("controlled_generic_cubic_model_requires_three_materialized_children")
    child_conditioned_scope = (
        recording_mode
        in {
            "original_second_capture",
            "scoped_second_capture",
            "synthetic_n5_explicit_scope_capture",
        }
        and child_count == 2
    ) or (recording_mode == "controlled_overlay" and child_count == 3)
    if condition_synthetic_provider_on_child_sources and (
        not child_conditioned_scope
        or not materialize_source_parameters
        or not synthetic_settled_provider
    ):
        raise ValueError("child_conditioned_synthetic_provider_scope_invalid")
    if raw_request_override is not None and (
        type(raw_request_override) is not str or not raw_request_override.strip()
    ):
        raise ValueError("controlled_n4_raw_request_override_invalid")
    if materialize_source_parameters and source_root is None:
        # Choose and produce the admitted tiny input root before seeding any
        # selected source. The opt-in must not silently read the production
        # checkout's full catalog just because a caller omitted a path.
        from tests._helpers.candidate_cycle_source_profile import (
            build_candidate_cycle_substrate_route_inputs,
        )

        source_root = build_candidate_cycle_substrate_route_inputs(
            tmp_path / "generic-v3-selected-source",
            include_owner_slot_manifest=True,
            owner_knob_dictionary=_declared_generic_component_knobs(recording_mode),
        ).root
    selected_source_root = (
        Path(source_root).resolve(strict=True) if source_root is not None else None
    )
    if selected_source_root == REPO_ROOT.resolve():
        raise ValueError("controlled_n4_candidate_source_root_must_be_fixture_owned")
    source_root_witness: dict[str, Any] = {}

    candidate_scm_overrides = _validated_candidate_scm_overrides_by_child(
        candidate_scm_overrides_by_child_index,
        child_count=child_count,
    )

    monkeypatch.setenv("POLISYOS_EXECUTION_PROFILE", "dev")
    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    monkeypatch.setenv("POLISYOS_CONTROL_STATE_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("POLISYOS_CONTROL_SQLITE_PATH", (tmp_path / "control.sqlite3").as_posix())
    monkeypatch.setenv("POLISYOS_CACHE_HOME", (tmp_path / "runtime-cache").as_posix())
    monkeypatch.setenv("JAX_PLATFORMS", "cpu")
    monkeypatch.setenv("OMP_NUM_THREADS", "1")

    if catalog_source_selection is not None and (
        not materialize_source_parameters or source_root is None or catalog_serving_source is None
    ):
        raise ValueError("controlled_n4_external_catalog_requires_materialized_source_pair")
    catalog_selection = None
    effective_catalog_source = catalog_serving_source
    selected_catalog_readback = None
    l6_source_reads = []
    bind_expected_l6_source = None
    assert_l6_adapter_installed = None
    source_root_witness: dict[str, Any] = {}
    if selected_source_root is not None:
        if catalog_source_selection is not None:
            from polisyos.runtime.quality.substrate_registry import (
                resolve_catalog_serving_source,
            )

            _require_catalog_selection_source_path(
                catalog_source_selection,
                catalog_serving_source,
            )
            selected_catalog_source = resolve_catalog_serving_source(
                selected_source_root,
                selection=catalog_source_selection,
                requested_profile=catalog_source_selection.catalog_run_profile,
            )
            if selected_catalog_source != catalog_serving_source:
                raise ValueError("controlled_n4_external_catalog_source_identity_mismatch")
            catalog_selection = catalog_source_selection
        else:
            catalog_selection, selected_catalog_source = (
                build_candidate_cycle_catalog_serving_source(selected_source_root)
            )
            if catalog_serving_source is not None and (
                catalog_serving_source.repo_root.resolve() != selected_catalog_source.repo_root
                or catalog_serving_source.database_path.resolve()
                != selected_catalog_source.database_path.resolve()
                or catalog_serving_source.catalog_run_profile
                != selected_catalog_source.catalog_run_profile
            ):
                raise ValueError("controlled_n4_selected_catalog_source_conflict")
        effective_catalog_source = selected_catalog_source
        selected_catalog_readback = candidate_cycle_catalog_source_readback(
            effective_catalog_source.database_path
        )
        (
            l6_source_reads,
            bind_expected_l6_source,
            assert_l6_adapter_installed,
        ) = install_candidate_cycle_l6_source_root_reader(
            monkeypatch,
            code_root=REPO_ROOT,
            source_owner_root=selected_source_root,
        )
    source_recordings = n4_contract._load_recordings(REPO_ROOT)
    recorded_problem_override = None
    if recording_mode in {
        "original_second_capture",
        "scoped_second_capture",
        "synthetic_n5_explicit_scope_capture",
    }:
        if recording_id != _RECORDING_ID or child_count != 2:
            raise ValueError("original_second_capture_selector_or_child_count_mismatch")
        matches = [
            item
            for item in source_recordings
            if item.get("recording_id") == _ORIGINAL_SECOND_CAPTURE_RECORDING_ID
        ]
        if len(matches) != 1:
            raise RuntimeError("original_second_capture_recording_not_unique")
        source_recording = matches[0]
        if (
            source_recording.get("design_problem_id") != recording_id
            or source_recording.get("recording_content_hash")
            != _ORIGINAL_SECOND_CAPTURE_CONTENT_HASH
        ):
            raise RuntimeError("original_second_capture_identity_or_content_hash_mismatch")
        if recording_mode == "scoped_second_capture":
            recording = _scoped_second_capture_recording(source_recording)
        elif recording_mode == "synthetic_n5_explicit_scope_capture":
            recording = _synthetic_n5_explicit_scope_recording(source_recording)
        else:
            recording = copy.deepcopy(source_recording)
    elif recording_mode == "controlled_overlay":
        source_recording = next(
            item for item in source_recordings if item.get("design_problem_id") == recording_id
        )
        source_problem = _current_compiler_problem(source_recording)
        if child_count == 2:
            recording = _two_child_recording(
                source_recording,
                outcome_variable=source_problem.outcome_of_interest.target_variable,
                declared_component_scopes=declared_component_scopes,
            )
        elif child_count == 3:
            recording = _three_child_recording(
                source_recording,
                outcome_variable=source_problem.outcome_of_interest.target_variable,
                new_synthetic_critic_review=synthetic_settled_provider,
            )
        else:
            raise ValueError("controlled_n4_child_count_unsupported")
    elif recording_mode == "served_tax_global_scalar":
        if recording_id != _RECORDING_ID or child_count != 1:
            raise ValueError("served_tax_global_scalar_selector_or_child_count_mismatch")
        source_recording = next(
            item for item in source_recordings if item.get("design_problem_id") == recording_id
        )
        recording = copy.deepcopy(source_recording)
        recorded_problem_override = _declared_fiscal_tax_problem(
            _current_compiler_problem(source_recording),
            prior_balance_candidate_input=fiscal_prior_balance_candidate_input,
            fiscal_comparison_candidate_input=fiscal_comparison_candidate_input,
        )
    elif recording_mode == "served_wdi_global_scalar":
        if recording_id != _RECORDING_ID or child_count != 1:
            raise ValueError("served_wdi_global_scalar_selector_or_child_count_mismatch")
        from tests._helpers import acquisition_chain

        source_recording = acquisition_chain.load_served_wdi_generation_recording(REPO_ROOT)
        if source_recording.get("design_problem_id") != recording_id:
            raise RuntimeError("served_wdi_global_scalar_recording_identity_mismatch")
        source_problem = _current_compiler_problem(source_recording)
        recorded_problem_override = acquisition_chain.controlled_served_wdi_problem(
            source_problem,
            raw_request=acquisition_chain.SERVED_WDI_FISCAL_REQUEST,
        )
        if wdi_candidate_only_source_text_override is not None:
            if wdi_candidate_only_source_text_override != _SERVED_WDI_N7_CANDIDATE_ONLY_SOURCE:
                raise ValueError("served_wdi_candidate_only_override_not_registered")
            problem_payload = recorded_problem_override.model_dump(mode="python")
            constraints = problem_payload.get("constraints")
            provenance = problem_payload.get("nl_provenance")
            if not isinstance(constraints, list) or not isinstance(provenance, dict):
                raise ValueError("served_wdi_candidate_only_override_owner_missing")
            candidate_only_constraints = [
                item
                for item in constraints
                if isinstance(item, dict) and item.get("constraint_id") == "no_authority_without_a"
            ]
            if (
                len(candidate_only_constraints) != 1
                or candidate_only_constraints[0].get("source_text")
                != acquisition_chain.SERVED_WDI_CANDIDATE_ONLY_SOURCE
            ):
                raise ValueError("served_wdi_candidate_only_override_source_mismatch")
            candidate_only_constraints[0]["source_text"] = wdi_candidate_only_source_text_override
            provenance["raw_request"] = (
                f"{acquisition_chain.SERVED_WDI_FISCAL_SCOPE_SOURCE} "
                f"{wdi_candidate_only_source_text_override}"
            )
            recorded_problem_override = type(recorded_problem_override).model_validate(
                problem_payload
            )
        recording = acquisition_chain.controlled_served_wdi_generation_recording(
            source_recording,
            outcome_variable=recorded_problem_override.outcome_of_interest.target_variable,
        )
    else:
        raise ValueError("controlled_n4_recording_mode_unsupported")
    _bind_source_recorded_n4_retry_inputs(source_recording, monkeypatch)
    source_recording_snapshot = copy.deepcopy(source_recording)
    source_recording_id = str(source_recording["recording_id"])
    source_recording_content_hash = str(source_recording["recording_content_hash"])
    if recording_mode == "controlled_overlay" and (
        recording.get("recording_source")
        != (
            "synthetic_three_child_overlay_of_recorded_capture"
            if child_count == 3
            else "synthetic_two_child_overlay_of_recorded_capture"
        )
        or recording.get("derived_from_recording_id") != source_recording_id
        or recording.get("derived_from_content_hash") != source_recording_content_hash
    ):
        raise AssertionError("controlled_n4_recording_source_lineage_mismatch")
    if recording_mode == "served_wdi_global_scalar" and (
        recording.get("recording_source") != "synthetic_controlled_overlay_of_recorded_capture"
        or recording.get("derived_from_recording_id") != source_recording_id
        or recording.get("derived_from_content_hash") != source_recording_content_hash
    ):
        raise AssertionError("served_wdi_global_scalar_recording_source_lineage_mismatch")
    if recording_mode == "synthetic_n5_explicit_scope_capture" and (
        recording.get("recording_source") != "synthetic_n5_explicit_scope_second_capture"
        or recording.get("derived_from_recording_id") != source_recording_id
        or recording.get("derived_from_content_hash") != source_recording_content_hash
    ):
        raise AssertionError("synthetic_n5_scope_source_lineage_mismatch")
    if recording_mode in {"original_second_capture", "served_tax_global_scalar"} and (
        recording != source_recording_snapshot
    ):
        raise AssertionError("original_second_capture_recording_was_mutated")
    recorded_problem = recorded_problem_override or _current_compiler_problem(
        source_recording
        if recording_mode in {"scoped_second_capture", "synthetic_n5_explicit_scope_capture"}
        else recording
    )
    if (
        (preapprove_compiler_scope_before_request or recording_mode == "controlled_overlay")
        and synthetic_settled_provider
        and recording_mode
        in {
            "original_second_capture",
            "scoped_second_capture",
            "synthetic_n5_explicit_scope_capture",
            "controlled_overlay",
        }
        and (child_count == 2 or (recording_mode == "controlled_overlay" and child_count == 3))
        and raw_request_override is None
    ):
        # Derive only the controlled reply. Keep the recording and request unchanged.
        quote = _candidate_only_constraint_source_text(recorded_problem)
        if not quote or quote not in recorded_problem.nl_provenance.raw_request:
            raise ValueError("authored_candidate_constraint_quote_not_in_request")
        problem_payload = recorded_problem.model_dump(mode="python")
        for item in problem_payload["constraints"]:
            if item.get("constraint_id") == "no_authority_without_a":
                item["description"] = quote
        recorded_problem = type(recorded_problem).model_validate(problem_payload)
    if raw_request_override is not None:
        request_scope = (
            recording_mode == "controlled_overlay"
            and child_count == 3
            and materialize_source_parameters
            and synthetic_settled_provider
            and condition_synthetic_provider_on_child_sources
        )
        original_capture_scope_request = (
            recording_mode in {"original_second_capture", "synthetic_n5_explicit_scope_capture"}
            and child_count == 2
            and materialize_source_parameters
            and synthetic_settled_provider
            and condition_synthetic_provider_on_child_sources
        )
        wdi_n7_scope_request = (
            recording_mode == "served_wdi_global_scalar"
            and child_count == 1
            and materialize_source_parameters
            and synthetic_settled_provider
            and not condition_synthetic_provider_on_child_sources
            and wdi_candidate_only_source_text_override == _SERVED_WDI_N7_CANDIDATE_ONLY_SOURCE
        )
        fiscal_candidate_input_scope_request = (
            fiscal_prior_balance_candidate_input
            and recording_mode == "served_tax_global_scalar"
            and child_count == 1
            and materialize_source_parameters
            and synthetic_settled_provider
            and not condition_synthetic_provider_on_child_sources
        )
        normalized_request = raw_request_override.casefold()
        candidate_only_constraints = tuple(
            constraint
            for constraint in recorded_problem.constraints
            if constraint.constraint_id == "no_authority_without_a"
        )
        if original_capture_scope_request:
            # This narrow original-capture fixture extends the retained text
            # with actual candidate observation coordinates. Preserve the
            # original request verbatim as a prefix so the source-replay case
            # stays recognizable and its captured response lineage is intact.
            required_request_markers = (
                "economic.gdp",
                "ukraine",
                "national economy",
                "2024-01-01",
                "2026-12-31",
                "observation time",
                "annual",
                "calendar year",
                "usd",
                "country",
                "candidate-only",
            )
            request_scope = _matches_registered_candidate_request(
                raw_request_override, _original_second_capture_candidate_only_raw_request()
            )
        elif wdi_n7_scope_request:
            required_request_markers = (
                "economic.gdp",
                "ukraine",
                "national economy",
                "2024-01-01",
                "2024-12-31",
                "observation time",
                "annual",
                "calendar year",
                "usd",
                "country",
                "candidate-only",
            )
            request_scope = _matches_registered_candidate_request(
                raw_request_override, recorded_problem.nl_provenance.raw_request
            )
        elif fiscal_candidate_input_scope_request:
            required_request_markers = (
                "economic.fiscal_balance",
                "ukraine",
                "general government",
                "2023",
                "observation time",
                "annual",
                "calendar year",
                "usd",
                "country",
                "prior observed",
                "candidate-only",
                "government.balance",
            )
            if fiscal_comparison_candidate_input:
                required_request_markers += (
                    "germany",
                    "separate prior observation",
                )
            request_scope = _matches_registered_candidate_request(
                raw_request_override, recorded_problem.nl_provenance.raw_request
            )
        else:
            required_request_markers = (
                "tax_relief_rate",
                "procurement_shock_intensity",
                "budget_allocation_multiplier",
                "together",
                "joint candidate",
                "simulation",
                "candidate-only",
                "does not establish policy authority",
                "adoption",
                "verified coupling",
                "an effect",
                "child-to-parent refinement",
            )
            # The overlay owns a new parent ID. Resolve its request from
            # the selected recording, keeping the three-child scope mandatory.
            request_scope = request_scope and _matches_registered_candidate_request(
                raw_request_override,
                _controlled_overlay_candidate_only_raw_request(recording_id),
            )
        if (
            not request_scope
            or any(marker not in normalized_request for marker in required_request_markers)
            or len(candidate_only_constraints) != 1
            or not isinstance(candidate_only_constraints[0].source_text, str)
            or candidate_only_constraints[0].source_text not in raw_request_override
        ):
            raise ValueError("controlled_n4_raw_request_override_scope_mismatch")
        problem_payload = recorded_problem.model_dump(mode="python")
        if (recording_mode == "controlled_overlay" and child_count == 3) or (
            recording_mode == "synthetic_n5_explicit_scope_capture"
            and preapprove_compiler_scope_before_request
        ):
            for constraint_payload in problem_payload["constraints"]:
                if constraint_payload.get("constraint_id") == "no_authority_without_a":
                    constraint_payload["description"] = constraint_payload["source_text"]
        provenance_payload = recorded_problem.nl_provenance.model_dump(mode="python")
        provenance_payload.update(
            {
                "raw_request": raw_request_override,
                "source_surface": "runtime.control.nl_request",
            }
        )
        problem_payload.update(
            {
                "problem_statement": raw_request_override,
                "nl_provenance": provenance_payload,
            }
        )
        recorded_problem = type(recorded_problem).model_validate(problem_payload)
    if recording_mode == "synthetic_n5_explicit_scope_capture":
        problem_payload = recorded_problem.model_dump(mode="python")
        provenance = problem_payload["nl_provenance"]
        provenance["raw_request"] = f"{provenance['raw_request']} {_SYNTHETIC_N5_SCOPE_DISCLOSURE}"
        problem_payload["problem_statement"] = (
            f"{problem_payload['problem_statement']} {_SYNTHETIC_N5_SCOPE_DISCLOSURE}"
        )
        recorded_problem = type(recorded_problem).model_validate(problem_payload)
    if recording_mode == "served_tax_global_scalar" and synthetic_settled_provider:
        # New requests can only ground constraints in the actual source
        # words. Retain the recorded proposal and change the fixture sent
        # through the compiler, not its accepted product or selection key.
        scoped_payload = recorded_problem.model_dump(mode="python")
        for constraint in scoped_payload["constraints"]:
            source_text = constraint["source_text"]
            if (
                constraint["admissibility_basis"] != "request_text"
                or not source_text
                or source_text not in recorded_problem.nl_provenance.raw_request
            ):
                raise ValueError("n7_source_constraint_not_captured")
            constraint["description"] = source_text
        recorded_problem = type(recorded_problem).model_validate(scoped_payload)
    if runtime_hints_overlay:
        recorded_problem = recorded_problem.model_copy(
            update={
                "runtime_hints": {
                    **recorded_problem.runtime_hints,
                    **dict(runtime_hints_overlay),
                }
            }
        )
        recorded_problem = type(recorded_problem).model_validate(
            recorded_problem.model_dump(mode="python")
        )
    projected_source_recording = (
        _n7_project_source_action_recording(
            source_recording,
            problem=recorded_problem,
            operator_kind="tax_relief_rate",
            target_world_slot="global.tax_rate",
            include_declared_bounds=True,
            bind_review_at_request=True,
        )
        if source_action_projection == "declared_tax_rate_action"
        else None
    )
    if (
        recording_mode == "served_tax_global_scalar"
        and synthetic_settled_provider
        and source_action_projection is None
    ):
        recording = _fiscal_candidate_recording(source_recording)
        if source_recording != source_recording_snapshot:
            raise AssertionError("fiscal_projection_changed_historical_source")
    provider_profile = None
    declared_recording: dict[str, Any] | None = None
    if synthetic_settled_provider:
        declared_recording = (
            projected_source_recording
            if projected_source_recording is not None
            else copy.deepcopy(recording)
        )
        if recording_mode == "original_second_capture":
            # Returned stage bodies remain exact selected source bodies. This
            # new profile declares successful stage functions and new test usage;
            # it never reprices the capture's genuinely unknown failed calls.
            fixture_id = (
                "synthetic_generic_stages_"
                + str(recording["recording_content_hash"]).removeprefix("sha256:")[:20]
            )
            declared_recording.update(
                {
                    "fixture_id": fixture_id,
                    "recording_id": fixture_id,
                    "recording_source": "synthetic_stage_functions_from_recorded_capture",
                    "derived_from_recording_id": source_recording_id,
                    "derived_from_content_hash": source_recording_content_hash,
                }
            )
            declared_recording["recording_content_hash"] = gy_content_hash(
                {
                    name: value
                    for name, value in declared_recording.items()
                    if name != "recording_content_hash"
                }
            )
        provider_profile = synthetic_controlled_candidate_provider_profile(
            source_recording,
            declared_recording,
            problem=recorded_problem,
            evidence_root=tmp_path / "synthetic-stage-exchanges",
        )
    controlled_candidate_gateway.set_fixture(
        copy.deepcopy(recording) if recording_mode == "original_second_capture" else recording,
        problem=recorded_problem,
        provider_profile=provider_profile,
        compiler_reply_factory=compiler_reply_factory,
    )
    if provider_profile is not None:
        from polisyos.runtime.http.services.control import generation_cycle as compiler_owner

        original_compiler = compiler_owner.build_design_problem_from_nl_request

        async def compile_and_bind_actual_profile(**kwargs: Any) -> Any:
            problem = await original_compiler(**kwargs)
            controlled_candidate_gateway.admit_compiled_problem(problem)
            return problem

        monkeypatch.setattr(
            compiler_owner, "build_design_problem_from_nl_request", compile_and_bind_actual_profile
        )
    model_id = str(recording["model_id"])
    request_json = {
        "request": recorded_problem.nl_provenance.raw_request,
        "llm_model": model_id,
        "context": {
            "evaluation_safety_attempt": _valid_intake_for_mode("simulate_only").model_dump(
                mode="json"
            )
        },
    }
    if preapprove_compiler_scope_before_request:
        if not synthetic_settled_provider:
            raise ValueError("controlled_n4_compiler_scope_preapproval_requires_provider_profile")
        # Admit the exact served compiler scope before the synthetic preflight
        # emits its first provider request. The preflight remains bound to the
        # already validated fixture problem below.
        expected_selection_ref = controlled_candidate_gateway.preapprove_compiler_scope(
            problem=recorded_problem,
            compiler_context=request_json["context"],
            trusted_source_context={},
        )
        if provider_profile is None:
            raise AssertionError("controlled_n4_preapproved_provider_profile_missing")
        provider_profile = dataclasses.replace(
            provider_profile,
            expected_compiled_profile_selection_ref=expected_selection_ref,
        )
        controlled_candidate_gateway.set_fixture(
            copy.deepcopy(recording) if recording_mode == "original_second_capture" else recording,
            problem=recorded_problem,
            provider_profile=provider_profile,
            compiler_reply_factory=compiler_reply_factory,
        )
    cas_root = tmp_path / ".polisyos"
    if runtime_api_context is None:
        runtime_api_context = build_runtime_api_context(
            cas_root=cas_root,
            core_runs_root=cas_root / "runs",
        )
    else:
        cas_root = Path(runtime_api_context.cas_root)

    if grounding_only_empty_source and recording_mode not in {
        "original_second_capture",
        "synthetic_n5_explicit_scope_capture",
    }:
        raise ValueError("controlled_n4_grounding_only_requires_second_capture_family")
    if selected_skg_source_override is None:
        selected_skg_source = _seed_controlled_selected_skg_source(
            selected_source_root or tmp_path,
            recorded_problem=recorded_problem,
            source_root=selected_source_root,
        )
    else:
        selected_skg_source = _validate_controlled_skg_source(selected_skg_source_override)
        if selected_source_root is None or not selected_skg_source.db_path.is_relative_to(
            selected_source_root.resolve()
        ):
            raise ValueError("controlled_n4_selected_skg_override_outside_source_root")
    # Child and joint outputs have independent scratch directories. Their
    # input stays under the root admitted for the parent, including when
    # the helper seeded its own local database.
    admitted_skg_root = selected_source_root or tmp_path / "controlled-candidate-source"
    selected_skg_db_path = selected_skg_source.db_path
    selected_skg_version_id = selected_skg_source.version_id
    selected_skg_snapshot_ref = selected_skg_source.snapshot_ref
    source_identity_checkpoints = [_validate_controlled_skg_source(selected_skg_source).sha256]
    profile_rule = {}
    if recording_mode == "served_tax_global_scalar":
        from polisyos.ir.kernel import DEFAULT_SLOT_REGISTRY

        tax_slot = DEFAULT_SLOT_REGISTRY.slots["global.tax_rate"]
        assert tax_slot.unit is not None
        profile_rule = {
            "rule_operator_kind": "tax_relief_rate",
            "rule_parameter_id": "rate",
            "rule_target_world_slot": "global.tax_rate",
            "rule_unit_id": tax_slot.unit.unit_id,
            "rule_minimum": 0,
            "rule_maximum": 1,
            "target_baseline": 0.3,
            "outcome_baseline": 100.0,
        }
    elif recording_mode == "served_wdi_global_scalar":
        from polisyos.ir.kernel import DEFAULT_SLOT_REGISTRY

        balance_slot = DEFAULT_SLOT_REGISTRY.slots.get("government.balance")
        if balance_slot is None or balance_slot.unit is None:
            raise ValueError("served_wdi_global_scalar_balance_slot_unit_not_registered")
        profile_rule = {
            "rule_operator_kind": "budget_allocation_multiplier",
            "rule_parameter_id": "multiplier",
            "rule_target_world_slot": "government.balance",
            "rule_unit_id": balance_slot.unit.unit_id,
            "rule_minimum": 1,
            "rule_maximum": 2,
            "target_baseline": 0.0,
            "outcome_baseline": 0.0,
        }
    with catalog_serving_source_scope(effective_catalog_source):
        base_profile, base_declaration = _configured_procurement_profile(
            recorded_problem=recorded_problem,
            tmp_path=tmp_path,
            selected_skg_source=selected_skg_source,
            source_root=selected_source_root,
            artifact_store=runtime_api_context.store,
            tenant_id=tenant_id,
            cell_id=cell_id,
            repo_root=selected_source_root,
            **profile_rule,
        )
    base_wmr = base_profile.context_inputs.world_model_record
    if (
        base_wmr.skg_causal_prior_ref.skg_snapshot_ref != selected_skg_snapshot_ref
        or base_wmr.skg_causal_prior_ref.skg_version_id != str(selected_skg_version_id)
    ):
        raise AssertionError("controlled_n4_preflight_wmr_source_not_selected")
    base_inputs = base_profile.context_inputs
    if (
        base_inputs.world_model_record.skg_causal_prior_ref.skg_snapshot_ref
        != selected_skg_snapshot_ref
        or base_inputs.world_model_record.skg_causal_prior_ref.skg_version_id
        != str(selected_skg_version_id)
    ):
        raise AssertionError("controlled_n4_preflight_wmr_source_not_selected")
    preflight_context = build_cycle_substrate_context(
        design_problem_ref=cycle_job_design_problem_ref(recorded_problem),
        domain=recorded_problem.domain,
        substrate_registry=base_inputs.substrate_registry,
        selected_registry_entry_hashes=base_inputs.selected_registry_entry_hashes,
        world_model_record=base_inputs.world_model_record,
        intervention_substrate=base_inputs.intervention_substrate,
        candidate_levers=base_inputs.candidate_levers,
        transport_context=base_inputs.transport_context,
        source_pack_content_hash=base_inputs.source_pack_content_hash,
        substrate_input_content_hash=base_inputs.substrate_input_content_hash,
    )
    _emit_served_phase(phase_callback, "fixture.n4_port.start")
    if provider_profile is not None:
        from polisyos.scientist.orchestration.llm.factory import (
            GatewayLLMConfig,
            create_traced_gateway_client,
        )

        # The prerequisite N4 pass uses the same typed synthetic stage contract
        # as the served worker. It is bound to the exact prepared problem and
        # uses explicitly synthetic usage; historical error rows stay on the
        # recorded-only path below.
        controlled_candidate_gateway.admit_compiled_problem(recorded_problem)
        n4_preflight_client = create_traced_gateway_client(
            model_name=model_id,
            provider_hint="controlled_local_gateway",
            run_id=f"generic-n4-preflight:{source_recording_id}",
            config=GatewayLLMConfig(
                base_url=controlled_candidate_gateway.base_url,
                api_key="sk-synthetic-local-fixture-key",
                timeout_s=30.0,
                max_retries=0,
                default_provider="controlled_local_gateway",
                capture_prompt=False,
                cache_ttl_s=0.0,
                cache_maxsize=0,
                enable_prompt_sanitizer=False,
            ),
            allow_simulation=False,
        )
        if n4_preflight_client is None:
            raise AssertionError("controlled_n4_synthetic_preflight_client_unavailable")
    else:
        n4_preflight_client = n4_contract.RecordedGenerationReplayClient(
            copy.deepcopy(recording)
            if recording_mode == "original_second_capture"
            else projected_source_recording
            if projected_source_recording is not None
            else recording
        )
    n4_port = N4GenerationPort(
        model_id=model_id,
        llm_client=n4_preflight_client,
        repo_root=selected_source_root or REPO_ROOT,
        cycle_substrate_context=preflight_context,
    )
    selected_l6_bundle = base_profile.context_inputs.intervention_substrate
    selected_l6_witness = None
    l6_read_start = len(l6_source_reads)
    if selected_source_root is not None:
        import hashlib

        from polisyos.runtime.quality.intervention_substrate import default_l6_bundle_paths
        from polisyos.runtime.quality.world_model_record import _parse_skg_snapshot_ref

        if (
            effective_catalog_source is None
            or selected_catalog_readback is None
            or selected_l6_bundle is None
            or bind_expected_l6_source is None
            or assert_l6_adapter_installed is None
        ):
            raise AssertionError("controlled_n4_selected_source_owner_missing")
        selected_l1_path = effective_catalog_source.database_path.resolve(strict=True)
        selected_l2_ref = base_wmr.skg_causal_prior_ref
        parsed_skg = _parse_skg_snapshot_ref(selected_l2_ref.skg_snapshot_ref)
        selected_l2_path = parsed_skg.db_path.resolve(strict=True)
        expected_l1_path = (
            (catalog_selection.snapshot_root / catalog_selection.database_relative_path).resolve(
                strict=True
            )
            if catalog_source_selection is not None and catalog_selection is not None
            else selected_l1_path
        )
        if (
            expected_l1_path != selected_l1_path
            or (
                catalog_source_selection is None
                and not selected_l1_path.is_relative_to(selected_source_root)
            )
            or selected_skg_source.db_path.resolve(strict=True) != selected_l2_path
            or parsed_skg.version_id != selected_skg_source.version_id
        ):
            raise AssertionError("controlled_n4_selected_l1_l2_source_root_mismatch")
        selected_l3_path = (selected_source_root / DEFAULT_L3_LEX_KG_PATH).resolve(strict=True)
        if not selected_l3_path.is_relative_to(selected_source_root):
            raise AssertionError("controlled_n4_selected_l3_path_outside_source_root")
        selected_l3_rows = _candidate_source_l3_row_counts(selected_l3_path)
        if max(selected_l3_rows.values(), default=0) >= 1000:
            raise AssertionError("controlled_n4_selected_l3_fixture_not_bounded")
        selected_l6_paths = default_l6_bundle_paths(
            REPO_ROOT, source_owner_root=selected_source_root
        )
        for name in (
            "intervention_knob_dictionary",
            "lex_intervention_map",
            "observation_to_contract_manifest",
        ):
            if not selected_l6_paths[name].is_file() or not selected_l6_paths[
                name
            ].resolve().is_relative_to(selected_source_root):
                raise AssertionError("controlled_n4_selected_l6_path_unbound:" + name)
        selected_l6_witness = bind_expected_l6_source(selected_l6_bundle)
        if n4_port._repo_root != selected_source_root:
            raise AssertionError("controlled_n4_port_source_root_mismatch")
        if (
            selected_catalog_readback["source_database_sha256"]
            != hashlib.sha256(selected_l1_path.read_bytes()).hexdigest()
        ):
            raise AssertionError("controlled_n4_selected_catalog_bytes_changed_before_n4")
        assert_l6_adapter_installed()
        source_root_witness = {
            "source_root": str(selected_source_root),
            "n4_repo_root": str(n4_port._repo_root),
            "selected_l1_dcat_path": str(selected_l1_path),
            "selected_l1_dcat_sha256": selected_catalog_readback["source_database_sha256"],
            "selected_catalog_readback": selected_catalog_readback,
            "catalog_selection": catalog_selection.model_dump(mode="json"),
            "catalog_source": {
                "repo_root": str(effective_catalog_source.repo_root),
                "snapshot_root": str(effective_catalog_source.snapshot_root),
                "database_path": str(effective_catalog_source.database_path),
                "catalog_run_profile": effective_catalog_source.catalog_run_profile,
                "selection_basis": effective_catalog_source.selection_basis,
            },
            "selected_l2_skg_path": str(selected_l2_path),
            "selected_l2_source_sha256": selected_skg_source.sha256,
            "selected_l2_version_id": parsed_skg.version_id,
            "selected_l3_lex_path": str(selected_l3_path),
            "selected_l3_row_counts": selected_l3_rows,
            "selected_l6_bundle_paths": selected_l6_witness["paths"],
            "selected_l6_path_sha256": selected_l6_witness["file_sha256"],
            "selected_l6_bundle_content_hash": selected_l6_bundle.content_hash,
            "selected_l6_source_witness": selected_l6_witness,
        }
    actual_kref_repo_roots: list[str] = []
    if selected_source_root is not None:
        original_kref_builder = credal_reference.build_credal_reference
        selected_root_kref_builder = bind_candidate_cycle_kref_builder_root(
            original_kref_builder,
            expected_repo_root=selected_source_root,
            observed_repo_roots=actual_kref_repo_roots,
            mismatch_code="controlled_n4_actual_kref_repo_root_mismatch",
        )

        monkeypatch.setattr(
            credal_reference,
            "build_credal_reference",
            selected_root_kref_builder,
        )
        monkeypatch.setattr(
            design_generation,
            "build_credal_reference",
            selected_root_kref_builder,
        )

    n4_awaitable = n4_port(recorded_problem, cycle_index=0)
    try:
        organ_run = (
            await run_catalog_source_awaitable(effective_catalog_source, n4_awaitable)
            if effective_catalog_source is not None
            else await n4_awaitable
        )
    finally:
        if provider_profile is not None:
            # TracedLLMClient does not expose a close method; its exact locally
            # configured GatewayLLMClient owns the loopback HTTP session.
            local_gateway_client = getattr(n4_preflight_client, "_client", None)
            close = getattr(local_gateway_client, "aclose", None)
            if callable(close):
                await close()
    _emit_served_phase(phase_callback, "fixture.n4_port.complete")
    selected_reference = organ_run.credal_reference
    if selected_reference is None:
        n4_result = getattr(organ_run, "result", None)
        lever_slice = getattr(n4_result, "lever_space_prompt_slice", None)
        failure_reason = getattr(lever_slice, "failure_reason", None)
        failure_exception_class = (
            failure_reason.partition(":")[2]
            if isinstance(failure_reason, str)
            and failure_reason.startswith("credal_reference_unavailable:")
            else None
        )
        degraded_artifacts = tuple(
            {
                "organ": getattr(item, "organ", None),
                "reason": getattr(item, "reason", None),
            }
            for item in (getattr(n4_result, "degraded_artifacts", ()) or ())
        )
        replayed_calls = tuple(
            {
                "call_index": getattr(item, "call_index", None),
                "role_hint": getattr(item, "role_hint", None),
                "status": getattr(item, "status", None),
                "model_id": getattr(item, "model_id", None),
                "error_type": getattr(item, "error_type", None),
                "error_status": getattr(item, "error_status", None),
            }
            for item in (getattr(n4_result, "llm_calls", ()) or ())
        )
        critique = getattr(organ_run, "critique", None)
        critique_metadata = getattr(critique, "metadata", {}) or {}
        critique_diagnostic = {
            "generator_path": critique_metadata.get("generator_path"),
            "degraded_reason": critique_metadata.get("degraded_reason"),
            "error": critique_metadata.get("error"),
            "reviewed_ir_ref": getattr(critique, "ir_ref", None),
            "problem_frame_ref": getattr(critique, "problem_frame_ref", None),
        }
        if recording_mode == "synthetic_n5_explicit_scope_capture":
            _, submitted_review = _recording_response_payload(
                recording["responses"], 9, expected_role="critic"
            )
            critique_diagnostic.update(
                submitted_ir_ref=submitted_review.get("ir_ref"),
                submitted_problem_frame_ref=submitted_review.get("problem_frame_ref"),
            )
            actual_bundle = getattr(organ_run, "trinity_bundle", None)
            if actual_bundle is not None:
                _, submitted_bundle = _recording_response_payload(
                    recording["responses"], 8, expected_role="formalizer"
                )
                expected_json = _validated_formalizer_payload_bundle(
                    submitted_bundle
                ).model_dump_json(indent=2)
                actual_json = actual_bundle.model_dump_json(indent=2)
                if expected_json != actual_json:
                    difference = next(
                        (
                            i
                            for i, pair in enumerate(zip(expected_json, actual_json, strict=False))
                            if pair[0] != pair[1]
                        ),
                        min(len(expected_json), len(actual_json)),
                    )
                    start = max(0, difference - 48)
                    critique_diagnostic.update(
                        bundle_first_difference=difference,
                        expected_bundle_excerpt=expected_json[start : difference + 80],
                        actual_bundle_excerpt=actual_json[start : difference + 80],
                    )
        raise AssertionError(
            "controlled_n4_selected_credal_reference_missing:"
            f"result_status={getattr(n4_result, 'status', None)!r}; "
            f"failure_reason={failure_reason!r}; "
            f"failure_exception_class={failure_exception_class!r}; "
            f"degraded_artifacts={degraded_artifacts!r}; "
            f"critique_diagnostic={critique_diagnostic!r}; "
            f"replayed_calls={replayed_calls!r}"
        )
    if selected_source_root is not None:
        if (
            effective_catalog_source is None
            or selected_catalog_readback is None
            or selected_l6_bundle is None
            or selected_l6_witness is None
        ):
            raise AssertionError("controlled_n4_actual_source_readback_inputs_missing")
        if not actual_kref_repo_roots:
            raise AssertionError("controlled_n4_actual_kref_builder_not_observed")
        source_root_witness["actual_kref_build_repo_roots"] = actual_kref_repo_roots
        actual_kref_witness = candidate_cycle_kref_source_witness(
            selected_reference,
            source_root=selected_source_root,
            expected_skg_ref=base_inputs.world_model_record.skg_causal_prior_ref,
            catalog_source=effective_catalog_source,
            expected_catalog_readback=selected_catalog_readback,
            expected_l6_bundle=selected_l6_bundle,
            expected_l6_witness=selected_l6_witness,
            actual_l6_reads=l6_source_reads[l6_read_start:],
        )
        actual_kref_witness["l2_projection"] = {
            "causal_edge_ids": sorted(
                edge.edge_id
                for edge in selected_reference.essential_edges.values()
                if edge.modality == "L2_CAUSAL_EDGE"
            ),
            "canonical_variable_edges": [
                edge.to_payload()
                for _key, edge in sorted(selected_reference.essential_edges.items())
                if edge.modality == "L2_CANONICAL_VARIABLE"
            ],
        }
        source_root_witness["actual_kref"] = actual_kref_witness

    selected_source_ref = base_inputs.world_model_record.skg_causal_prior_ref
    selected_source_profile = credal_reference_l2_source_profile(selected_reference)
    if selected_source_profile is None:
        raise AssertionError("controlled_n4_selected_skg_profile_missing")
    if (
        selected_source_profile.selection_owner != "world_model_record.skg_causal_prior_ref"
        or selected_source_profile.skg_causal_prior_ref != selected_source_ref
        or selected_source_profile.source_snapshot_authenticity != "not_established"
        or selected_source_profile.currentness_status != "not_established"
    ):
        raise AssertionError("controlled_n4_selected_skg_source_binding_mismatch")
    if effective_catalog_source is not None:
        catalog_source_profile = credal_reference_data_forge_catalog_source_profile(
            selected_reference
        )
        if (
            catalog_source_profile is None
            or catalog_source_profile.selection_owner != "catalog_serving_source_paths"
            or catalog_source_profile.catalog_run_profile
            != effective_catalog_source.catalog_run_profile
            or catalog_source_profile.selection_basis != effective_catalog_source.selection_basis
            or Path(catalog_source_profile.source_database_path).resolve()
            != effective_catalog_source.database_path.resolve()
        ):
            raise AssertionError("controlled_n4_selected_catalog_source_binding_mismatch")

    generation_result = getattr(organ_run, "result", None)
    if generation_result is None:
        raise AssertionError("controlled_n4_generation_result_missing")
    original_candidate_semantics: dict[str, tuple[str, str, tuple[str, ...]]] | None = None
    if recording_mode == "original_second_capture":
        if recording != source_recording_snapshot or source_recording != source_recording_snapshot:
            raise AssertionError("original_second_capture_recording_was_mutated")
    if recording_mode in {
        "original_second_capture",
        "scoped_second_capture",
        "synthetic_n5_explicit_scope_capture",
    }:
        if grounding_only_empty_source:
            _assert_original_second_capture_empty_input_result(
                generation_result,
                design_problem_ref=cycle_job_design_problem_ref(recorded_problem),
            )
        else:
            original_candidate_semantics = _assert_original_second_capture_generation_result(
                generation_result,
                design_problem_ref=cycle_job_design_problem_ref(recorded_problem),
                recording_id=source_recording_id,
                recording_content_hash=source_recording_content_hash,
            )
    if grounding_only_empty_source:
        return PreparedGenericN4GroundingProbe(
            recording=recording,
            source_recording_id=source_recording_id,
            source_recording_content_hash=source_recording_content_hash,
            recorded_problem=recorded_problem,
            result=generation_result,
            selected_skg_source=selected_skg_source,
            source_root=selected_source_root,
            source_root_witness=source_root_witness,
        )
    children = tuple(
        derive_n4_candidate_child_problems(
            recorded_problem,
            generation_result,
            model_id=model_id,
        )
    )
    if (
        len(children) != child_count
        or len({child.semantic_ref for child in children}) != child_count
    ):
        raise AssertionError(
            "controlled_n4_child_family_not_complete_and_distinct:"
            f"expected={child_count};observed={len(children)};"
            f"summary={generation_result.grounding_disposition_summary.model_dump(mode='json')!r};"
            f"dispositions={_grounding_disposition_diagnostic(generation_result)!r}"
        )
    if recording_mode in {
        "original_second_capture",
        "scoped_second_capture",
        "synthetic_n5_explicit_scope_capture",
    }:
        if original_candidate_semantics is None:
            raise AssertionError("original_second_capture_candidate_contract_not_loaded")
        _assert_original_second_capture_child_semantic_join(
            children,
            original_candidate_semantics,
        )
    parent_problem_ref = cycle_job_design_problem_ref(recorded_problem)
    child_keys = tuple(
        generic_n4_child_profile_selection_ref(
            child.problem,
            parent_problem_ref=parent_problem_ref,
            source_result_ref=child.source_result_ref,
            source_atom_refs=child.source_atom_refs,
            semantic_ref=child.semantic_ref,
        )
        for child in children
    )
    if len(set(child_keys)) != len(children):
        raise AssertionError("controlled_n4_child_profile_selection_not_unique")
    with pytest.raises(
        ValueError,
        match="generic_cycle_child_profile_selection_lineage_mismatch",
    ):
        generic_n4_child_profile_selection_ref(
            children[0].problem,
            parent_problem_ref=parent_problem_ref,
            source_result_ref=children[0].source_result_ref,
            source_atom_refs=("sha256:" + "f" * 64,),
            semantic_ref=children[0].semantic_ref,
        )

    if condition_synthetic_provider_on_child_sources:
        from polisyos.scientist.orchestration.llm._n4_request import _read_payload
        from tests._helpers.controlled_candidate_profile import (
            SyntheticCandidateProviderProfile,
        )

        if (
            type(provider_profile) is not SyntheticCandidateProviderProfile
            or declared_recording is None
        ):
            raise AssertionError("child_conditioned_synthetic_provider_profile_missing")
        child_source_recording = (
            declared_recording
            if recording_mode
            in {
                "controlled_overlay",
                "scoped_second_capture",
                "synthetic_n5_explicit_scope_capture",
            }
            else source_recording
        )
        if child_source_recording is declared_recording and (
            child_source_recording.get("derived_from_recording_id") != source_recording_id
            or child_source_recording.get("derived_from_content_hash")
            != source_recording_content_hash
        ):
            raise AssertionError("child_conditioned_overlay_lineage_not_established")
        child_profiles_by_selection_ref = {}
        for child, child_key in zip(children, child_keys, strict=True):
            child_profile = _child_conditioned_synthetic_provider_profile(
                source_recording=child_source_recording,
                base_controlled_recording=declared_recording,
                organ_run=organ_run,
                parent_problem=recorded_problem,
                child=child,
                child_profile_selection_ref=child_key,
                evidence_root=tmp_path / "synthetic-stage-exchanges",
            )
            if child_profile.profile_selection_ref != child_key:
                raise AssertionError("child_conditioned_provider_selection_ref_mismatch")
            if child_key in child_profiles_by_selection_ref:
                raise AssertionError("child_conditioned_provider_selection_ref_not_unique")
            child_profiles_by_selection_ref[child_key] = child_profile

        child_profiles_by_problem_ref: dict[str, tuple[str, Any]] = {}
        live_child_sources_by_problem_ref: dict[str, Any] = {}
        live_parent_result = None
        child_profile_selection_refs = set(child_keys)

        parent_completion = provider_profile.completion

        def complete_for_exact_child_source(
            request: dict[str, Any],
            *,
            raw_request: bytes,
            compiled_problem_ref: str | None,
        ) -> dict[str, Any]:
            request_context = _read_payload(request)
            if request_context["subject_ref"] not in child_profiles_by_problem_ref:
                raise ValueError("child_conditioned_provider_selection_not_admitted")
            return _complete_child_conditioned_provider_request(
                subject_ref=request_context["subject_ref"],
                request=request,
                raw_request=raw_request,
                compiled_problem_ref=compiled_problem_ref,
                parent_completion=parent_completion,
                child_profiles_by_problem_ref=child_profiles_by_problem_ref,
                child_keys=child_profile_selection_refs,
            )

        # Keep the root provider's normal behavior while routing only an
        # already-admitted child subject to its derived source profile.
        provider_profile = dataclasses.replace(
            provider_profile, child_completion=complete_for_exact_child_source
        )
        controlled_candidate_gateway.set_fixture(
            copy.deepcopy(recording),
            problem=recorded_problem,
            provider_profile=provider_profile,
            compiler_reply_factory=compiler_reply_factory,
        )

    with tenant_scope(None, tenant_id=tenant_id, cell_id=cell_id):
        substrate_registry_ref = persist_substrate_registry(
            runtime_api_context.store,
            base_inputs.substrate_registry,
        )
    generic_child_profiles_list = []
    for index, (child, child_key) in enumerate(zip(children, child_keys, strict=True)):
        _validate_controlled_skg_source(selected_skg_source)
        child_profile_id = f"v6-n4-child-{index}"
        lever = child.problem.candidate_lever_space.candidate_levers[0]
        operator_kind = lever.operator_kind
        target_world_slot = lever.target_slot
        component_rule_spec = None
        if materialize_source_parameters:
            operator_kind, target_world_slot, component_rule_spec = _source_component_rule_spec(
                organ_run, child
            )
        generic_child_profiles_list.append(
            _generic_profile_for_selection(
                tmp_path=tmp_path / "child-materializations" / child_profile_id,
                source_root=admitted_skg_root,
                base_profile=base_profile,
                base_declaration=base_declaration,
                profile_id=child_profile_id,
                profile_selection_ref=child_key,
                profile_selection_kind="n4_candidate_child",
                target_world_slot=target_world_slot,
                operator_kind=operator_kind,
                store=runtime_api_context.store,
                substrate_registry_ref=substrate_registry_ref,
                selected_skg_source=selected_skg_source,
                tenant_id=tenant_id,
                cell_id=cell_id,
                candidate_scm_overrides=candidate_scm_overrides.get(index),
                include_cyclic_ncm_alternative=include_cyclic_ncm_alternative,
                supported_ncm_alternative_order=supported_ncm_alternative_order,
                component_rule_spec=component_rule_spec,
            )
        )
        source_identity_checkpoints.append(
            _validate_controlled_skg_source(selected_skg_source).sha256
        )
    generic_child_profiles = tuple(generic_child_profiles_list)
    if any(
        profile.context_inputs.world_model_record.skg_causal_prior_ref != selected_source_ref
        for profile in generic_child_profiles
    ):
        raise AssertionError("controlled_n4_child_profiles_lost_selected_source")
    # Keep nested refs/context/N5 typed during provisional hash construction.
    # model_dump(mode="python") makes dictionaries that an unvalidated draft
    # cannot serialize through their declared model fields without warnings.
    template = generic_child_profiles[0]
    root_fields = {
        name: getattr(template, name)
        for name in type(template).model_fields
        if name != "content_hash"
    }
    root_fields.update(
        {
            "profile_id": "v6-generic-root",
            "profile_selection_ref": cycle_job_profile_selection_ref(recorded_problem),
            "profile_selection_kind": "problem",
        }
    )
    if materialize_source_parameters and len(generic_child_profiles) > 1:
        root_fields = _declared_additive_joint_root_fields(
            root_fields=root_fields,
            child_profiles=generic_child_profiles,
            store=runtime_api_context.store,
            selected_skg_source=selected_skg_source,
            tmp_path=tmp_path,
            source_root=admitted_skg_root,
            tenant_id=tenant_id,
            cell_id=cell_id,
            numeric_model=joint_numeric_model,
        )
    root_profile = _hashed_model(
        type(generic_child_profiles[0]),
        root_fields,
        hash_fn=gy_content_hash,
    )
    source_identity_checkpoints.append(_validate_controlled_skg_source(selected_skg_source).sha256)
    generic_profiles = (root_profile, *generic_child_profiles)
    if any(type(profile) is not GenericCycleSimulationProfileV1 for profile in generic_profiles):
        raise AssertionError("controlled_n4_profile_tuple_not_fully_typed")
    if any(
        profile.context_inputs.world_model_record.skg_causal_prior_ref != selected_source_ref
        for profile in generic_profiles
    ):
        raise AssertionError("controlled_n4_complete_profile_set_lost_selected_source")
    if provider_profile is not None:
        controlled_candidate_gateway.configure_child_profile_selections(
            child_keys,
            share_recording_with_children=not condition_synthetic_provider_on_child_sources,
        )
        canonical_derive = design_generation.derive_n4_candidate_child_problems

        def derive_and_bind_actual_family(problem: Any, result: Any, *, model_id: str) -> Any:
            nonlocal live_parent_result
            actual_children = canonical_derive(problem, result, model_id=model_id)
            if controlled_candidate_gateway.has_compiled_root(problem):
                family_changed = controlled_candidate_gateway.admit_actual_child_family(
                    parent_problem=problem,
                    root_result=result,
                    children=actual_children,
                )
                if family_changed and condition_synthetic_provider_on_child_sources:
                    actual_bindings = _child_conditioned_provider_profile_bindings(
                        parent_problem=problem,
                        children=actual_children,
                        child_profiles_by_selection_ref=child_profiles_by_selection_ref,
                    )
                    child_profiles_by_problem_ref.clear()
                    child_profiles_by_problem_ref.update(actual_bindings)
                    live_parent_result = result
                    live_child_sources_by_problem_ref.clear()
                    live_child_sources_by_problem_ref.update(
                        {
                            cycle_job_design_problem_ref(child.problem): child
                            for child in actual_children
                        }
                    )
                    child_profile_selection_refs.clear()
                    child_profile_selection_refs.update(
                        selection_ref for selection_ref, _profile in actual_bindings.values()
                    )
            return actual_children

        monkeypatch.setattr(
            design_generation, "derive_n4_candidate_child_problems", derive_and_bind_actual_family
        )

        original_reissue = GenericCycleSimulationAdmissionOwner.reissue_handoff_for_problem

        def reissue_and_bind_exact_child(owner: Any, *args: Any, **kwargs: Any) -> tuple[Any, Any]:
            previous_problem = kwargs.get("previous_problem")
            problem = kwargs.get("problem")
            previous_selection = kwargs.get("child_selection")
            rebound_handoff, rebound_selection = original_reissue(owner, *args, **kwargs)
            if previous_selection is None:
                if rebound_selection is not None:
                    raise ValueError("synthetic_provider_reissued_child_unexpected_selection")
                return rebound_handoff, rebound_selection
            if (
                type(previous_selection) is not GenericCycleSimulationChildSelectionV1
                or type(rebound_selection) is not GenericCycleSimulationChildSelectionV1
                or previous_problem != previous_selection.problem
                or problem != rebound_selection.problem
                or rebound_handoff.profile.profile_selection_ref
                != rebound_selection.profile_selection_ref
                or rebound_handoff.n4_child_profile_family_ref
                != rebound_selection.n4_child_profile_family_ref
            ):
                raise ValueError("synthetic_provider_reissued_child_owner_result_mismatch")
            if not condition_synthetic_provider_on_child_sources:
                raise ValueError("synthetic_provider_reissue_requires_conditioned_child_source")
            previous_child = live_child_sources_by_problem_ref.get(
                previous_selection.full_child_problem_ref
            )
            if (
                previous_child is None
                or previous_child.problem != previous_selection.problem
                or declared_recording is None
            ):
                raise ValueError("synthetic_provider_reissued_child_live_source_not_unique")
            if rebound_selection.profile_selection_ref not in child_profile_selection_refs:
                raise ValueError("synthetic_provider_reissued_child_selection_not_configured")
            rebound_child = dataclasses.replace(
                previous_child,
                problem=rebound_selection.problem,
            )
            rebound_provider_profile = _child_conditioned_synthetic_provider_profile(
                source_recording=child_source_recording,
                base_controlled_recording=declared_recording,
                organ_run=organ_run,
                parent_problem=previous_selection.parent_problem,
                live_parent_result=live_parent_result,
                child=rebound_child,
                child_profile_selection_ref=rebound_selection.profile_selection_ref,
                evidence_root=tmp_path / "synthetic-stage-exchanges",
                prior_child_problem_ref=previous_selection.full_child_problem_ref,
            )
            controlled_candidate_gateway.admit_reissued_child_selection(
                previous_selection=previous_selection,
                selection=rebound_selection,
                provider_profile=rebound_provider_profile,
                previous_child=previous_child,
                reissued_child=rebound_child,
                child_sources_by_problem_ref=live_child_sources_by_problem_ref,
                child_profiles_by_problem_ref=child_profiles_by_problem_ref,
                allowed_selection_refs=child_profile_selection_refs,
            )
            return rebound_handoff, rebound_selection

        monkeypatch.setattr(
            GenericCycleSimulationAdmissionOwner,
            "reissue_handoff_for_problem",
            reissue_and_bind_exact_child,
        )
    app_kwargs = {
        "cas_root": cas_root,
        "container_overrides": RuntimeContainerOverrides(runtime_api_context=runtime_api_context),
        "allow_fixture_identity": True,
        "generic_cycle_simulation_profiles": generic_profiles,
        "generic_cycle_simulation_root_profile_id": root_profile.profile_id,
        "repo_root": selected_source_root,
        "catalog_source_selection": catalog_selection,
        "catalog_run_profile": (
            catalog_selection.catalog_run_profile if catalog_selection is not None else None
        ),
    }
    return PreparedGenericN4ServedReplay(
        tmp_path=tmp_path,
        cas_root=cas_root,
        runtime_api_context=runtime_api_context,
        app_kwargs=app_kwargs,
        request_json=request_json,
        recording=recording,
        source_recording_id=source_recording_id,
        source_recording_content_hash=source_recording_content_hash,
        recorded_problem=recorded_problem,
        organ_run=organ_run,
        selected_reference=selected_reference,
        selected_source_ref=selected_source_ref,
        selected_source_profile=selected_source_profile,
        selected_skg_db_path=selected_skg_db_path,
        selected_skg_version_id=selected_skg_version_id,
        selected_skg_snapshot_ref=selected_skg_snapshot_ref,
        selected_skg_source=selected_skg_source,
        selected_skg_source_checkpoints=tuple(source_identity_checkpoints),
        base_profile=base_profile,
        base_declaration=base_declaration,
        generic_profiles=generic_profiles,
        generic_child_profiles=generic_child_profiles,
        children=children,
        child_keys=child_keys,
        root_profile=root_profile,
        model_id=model_id,
        tenant_id=tenant_id,
        cell_id=cell_id,
        source_root=selected_source_root,
        source_root_witness=source_root_witness,
    )


async def run_n4_control_worker_and_get(
    *,
    client: Any,
    app: Any,
    prepared: PreparedGenericN4ServedReplay,
    monkeypatch: Any,
    expected_failure_code: str,
    exercise_projection_controls: bool = True,
    remove_n5_writer: bool = False,
    expect_first_child_revision: bool = False,
    phase_callback: Any | None = None,
    controlled_candidate_gateway: Any,
) -> N4ServedRunReceipt:
    """POST, execute the actual control worker, and replay persisted history through GET.

    The clean GET is captured first. Negative control bytes and run-index overrides are
    restored before returning so a separate serving app can read the same run. The optional
    writer-removal control deletes N5 payload bytes after worker completion while retaining
    the returned reference and enclosing compiled-run markers. The optional local provider
    admits an incomplete child sequence only after the actual sibling failure is observed.
    """
    from polisyos.core.artifacts.ids import ArtifactID
    from polisyos.core.artifacts.manifest import ArtifactRef
    from polisyos.runtime.quality.generation_cycle import (
        GenerationCycleController,
        GenerationCycleError,
        load_joint_simulation_result,
    )
    from tests._helpers.control_worker import dispatch_one_control_job

    controller_run = GenerationCycleController.run
    child_attempts: list[str] = []
    completed_child_profile_ids: list[str] = []
    failed_child_profile_ids: list[str] = []
    successful_child_runs: list[Any] = []
    writer_removed_refs: list[ArtifactRef] = []
    written_blob_paths: set[Path] = set()
    actual_failure_code = "v6_controlled_second_n4_child_failure"

    async def fail_second_child(self: Any, *args: Any, **kwargs: Any) -> Any:
        handoff = getattr(self, "_generic_cycle_simulation_handoff", None)
        if handoff is None or handoff.profile.profile_selection_kind != "n4_candidate_child":
            return await controller_run(self, *args, **kwargs)
        child_attempts.append(handoff.profile.profile_id)
        if len(child_attempts) == 2:
            failed_child_profile_ids.append(handoff.profile.profile_id)
            raise GenerationCycleError(
                actual_failure_code,
                "controlled later N4 sibling failure",
            )
        run = await controller_run(self, *args, **kwargs)
        successful_child_runs.append(run)
        completed_child_profile_ids.append(handoff.profile.profile_id)
        return run

    with monkeypatch.context() as scoped:
        scoped.setattr(GenerationCycleController, "run", fail_second_child)
        if remove_n5_writer:
            from polisyos.core.artifacts.store import FileSystemCAS
            from polisyos.runtime.http.resilience import GuardedDependencyProxy

            store = app.state._control_service._artifact_store
            while type(store) is GuardedDependencyProxy:
                store = store._target
            if type(store) is not FileSystemCAS:
                raise AssertionError(
                    "n5_writer_artifact_store_not_established:"
                    f"{type(store).__module__}.{type(store).__qualname__}"
                )
            store_type = type(store)
            original_put_json = store_type.put_json

            def put_json_record_n5_payload(
                store_self: Any,
                obj: object,
                opts: Any,
                canon_spec: Any = None,
                *,
                return_selected_profile: bool = False,
            ) -> Any:
                ref = original_put_json(
                    store_self,
                    obj,
                    opts,
                    canon_spec,
                    return_selected_profile=return_selected_profile,
                )
                if opts.kind == "polisyos.runtime.joint_simulation_result":
                    blob_path, _manifest_path = store_self._paths(
                        ArtifactID.model_validate(ref.artifact_id)
                    )
                    if not blob_path.is_file():
                        raise AssertionError("n5_writer_removal_target_not_written")
                    written_blob_paths.add(blob_path)
                    writer_removed_refs.append(ArtifactRef.model_validate(ref))
                return ref

            scoped.setattr(store_type, "put_json", put_json_record_n5_payload)
        service = app.state._control_service

        def observed_sibling_failure() -> bool:
            return (
                len(child_attempts) == 2
                and completed_child_profile_ids == child_attempts[:1]
                and failed_child_profile_ids == child_attempts[1:]
            )

        # Scope this issuer to the sibling failure. A later budget run must
        # present its own stopping evidence, even for the same question.
        if getattr(service, "_local_nl_fixture", None) is not None:
            raise AssertionError("n4_sibling_fixture_already_installed")
        scoped.setattr(service, "_registry_providers", service._registry_providers)
        scoped.setattr(service, "_local_nl_fixture", None, raising=False)
        request_json = _selected_generic_n4_request_json(
            service=service,
            prepared=prepared,
            controlled_candidate_gateway=controlled_candidate_gateway,
            expected_partial_child_stages=1,
            expect_first_child_revision=expect_first_child_revision,
            partial_sibling_failure_check=observed_sibling_failure,
        )
        _emit_served_phase(phase_callback, "sibling.post.start")
        response = client.post(
            "/api/v1/control/runs/nl",
            headers={"Idempotency-Key": uuid.uuid4().hex},
            json=request_json,
        )
        if response.status_code != 200:
            raise AssertionError(f"n4_control_post_failed:{response.text}")
        accepted = response.json()
        if accepted.get("status") != "accepted":
            raise AssertionError("n4_control_post_not_accepted")
        job_id = str(accepted["job_id"])
        _emit_served_phase(phase_callback, "sibling.post.accepted", job_id=job_id)
        _emit_served_phase(phase_callback, "sibling.dispatch.start", job_id=job_id)
        dispatched = dispatch_one_control_job(
            store=service._control_store,
            handler=service._process_control_job,
            expected_job_id=accepted["job_id"],
        )
        _emit_served_phase(phase_callback, "sibling.dispatch.complete", job_id=job_id)
        if dispatched != accepted["job_id"]:
            raise AssertionError("n4_control_job_not_dispatched")
        job = service._control_store.get_job(accepted["job_id"])
        if job is None:
            raise AssertionError("n4_control_job_not_found_after_dispatch")
        if job.state != "completed":
            raise AssertionError(
                "n4_control_job_not_completed:"
                f"state={job.state!r}; error={job.error_message!r}; progress={job.progress!r}"
            )
        control_run_id = str(job.run_id or "")
        run_id = str(job.progress["core_run_id"])
        if not control_run_id or not run_id:
            raise AssertionError("n4_control_and_core_run_ids_not_established")
        # Lose the persisted payload only after the producer and the
        # checkpoint have finished. Earlier removal tests a different gate.
        for written_blob in written_blob_paths:
            written_blob.unlink()
        _emit_served_phase(
            phase_callback, "sibling.fresh_run_get.start", job_id=job_id, run_id=run_id
        )
        get_response = client.get(f"/api/v1/runs/{run_id}")
        _emit_served_phase(
            phase_callback,
            "sibling.fresh_run_get.complete",
            job_id=job_id,
            run_id=run_id,
        )
        if get_response.status_code != 200:
            raise AssertionError(f"n4_fresh_run_get_failed:{get_response.text}")
        get_payload = get_response.json()["run"]
        indexed_run = prepared.runtime_api_context.run_index.get_run_metadata(run_id)
        if (
            get_payload.get("run_id") != run_id
            or get_payload.get("control_job_id") != job_id
            or indexed_run.run_id != run_id
            or indexed_run.details.run_id != run_id
            or indexed_run.details.control_job_id != job_id
        ):
            raise AssertionError("n4_control_and_physical_run_identity_join_mismatch")
        projection = get_payload["generic_cycle_simulation"]
        observations = [
            row for row in projection["n5_observations"] if row["status"] == "joint_simulated"
        ]
        checkpoint = projection["recursive_cycle_checkpoint"]
        if remove_n5_writer:
            if not writer_removed_refs:
                # Preserve the actual pre-write refusal without exposing
                # model text, artifact IDs or exception messages.
                diagnostics = [
                    (
                        cycle.simulation.status,
                        tuple(
                            _safe_n5_diagnostic_code(code)
                            for code in cycle.simulation.authority_blockers
                        ),
                        cycle.simulation.generic_n5_input_ref is not None,
                        cycle.simulation.generic_n5_execution_ref is not None,
                    )
                    for child in successful_child_runs
                    for cycle in child.cycles
                ]
                raise AssertionError(
                    "n4_actual_n5_writer_was_not_removed:"
                    f"checkpoint={_safe_n5_diagnostic_code(checkpoint.get('status'))};"
                    f"limitation={_safe_n5_diagnostic_code(projection.get('n5_limitation_code'))};"
                    f"cycles={diagnostics!r}"
                )
            if observations or projection.get("n5_limitation_code") != (
                "generic_n5_persisted_lineage_not_established"
            ):
                raise AssertionError(
                    "n4_fresh_get_trusted_n5_marker_without_writer_payload:"
                    f"observations={observations!r}; "
                    f"n5_limitation_code={projection.get('n5_limitation_code')!r}; "
                    f"removed_refs={tuple(str(ref.artifact_id) for ref in writer_removed_refs)!r}"
                )
            if projection.get("child_profile_status") != "resolved":
                raise AssertionError("n4_writer_removal_lost_selected_child_profile_set")
            failed = checkpoint.get("failed_branches", [])
            if len(failed) != 1 or failed[0].get("error_code") != actual_failure_code:
                raise AssertionError("n4_writer_removal_changed_later_sibling_failure")
            if (
                checkpoint.get("status") != "partial"
                or checkpoint.get("publication_authority") is not False
            ):
                raise AssertionError("n4_writer_removal_checkpoint_status_not_preserved")
            indexed_run = prepared.runtime_api_context.run_index.get_run(run_id)
            if indexed_run is None:
                raise AssertionError("n4_writer_removal_run_index_missing")
            compiled_ref = next(
                ref
                for ref in indexed_run.details.root_artifacts
                if ref.kind == "runtime.compiled_recursive_generation_cycle"
            )
            from polisyos.core import canon
            from polisyos.runtime.http.services.control.generation_cycle import (
                CompiledRecursiveGenerationCycleRun,
            )
            from polisyos.runtime.quality.recursive_generation_cycle import RecursiveCycleNode

            with tenant_scope(
                None,
                tenant_id=prepared.tenant_id,
                cell_id=prepared.cell_id,
            ):
                compiled = CompiledRecursiveGenerationCycleRun.model_validate(
                    canon.from_canonical_bytes(
                        prepared.runtime_api_context.store.get_bytes(compiled_ref)
                    )
                )
            retained_refs: set[str] = set()
            for node in compiled.recursive_run.nodes:
                if not isinstance(node, RecursiveCycleNode):
                    continue
                if node.joint_simulation_ref is not None:
                    retained_refs.add(str(node.joint_simulation_ref.artifact_id))
                if node.cycle_run is None:
                    continue
                for cycle in node.cycle_run.cycles:
                    simulation_result_ref = cycle.simulation.simulation_result_ref
                    if simulation_result_ref is not None:
                        retained_refs.add(str(simulation_result_ref.artifact_id))
            removed_ids = {str(ref.artifact_id) for ref in writer_removed_refs}
            if not removed_ids or not removed_ids.issubset(retained_refs):
                node_markers = tuple(
                    (
                        type(node).__name__,
                        (
                            str(node.joint_simulation_ref.artifact_id)
                            if getattr(node, "joint_simulation_ref", None) is not None
                            else None
                        ),
                        getattr(node, "joint_simulation", None) is not None,
                    )
                    for node in compiled.recursive_run.nodes
                )
                raise AssertionError(
                    "n4_writer_removal_did_not_retain_reference_markers:"
                    f"removed={tuple(sorted(removed_ids))!r}; "
                    f"retained={tuple(sorted(retained_refs))!r}; "
                    f"nodes={node_markers!r}"
                )
            missing_ref_error = "joint_simulation_result_unavailable"
            for ref in writer_removed_refs:
                try:
                    load_joint_simulation_result(
                        ref,
                        store=prepared.runtime_api_context.store,
                    )
                except GenerationCycleError as exc:
                    if exc.code != missing_ref_error:
                        raise AssertionError("n4_writer_removal_refusal_code_mismatch") from exc
                else:
                    raise AssertionError("n4_writer_removal_payload_still_resolves")
            return N4ServedRunReceipt(
                accepted_payload=accepted,
                job_id=accepted["job_id"],
                job_state=job.state,
                control_run_id=control_run_id,
                run_id=run_id,
                failure_code=str(failed[0]["error_code"]),
                failure_message=str(failed[0]["error_message"]),
                get_payload=get_payload,
                projection=projection,
                successful_observation={},
                n5_result_ref=writer_removed_refs[0],
                checkpoint=checkpoint,
                actual_sibling_failure=failed[0],
                child_attempt_profile_ids=tuple(child_attempts),
                completed_child_profile_ids=tuple(completed_child_profile_ids),
                failed_child_profile_ids=tuple(failed_child_profile_ids),
                successful_child_runs=tuple(successful_child_runs),
                corrupt_projection=None,
                incomplete_profile_projection=None,
                missing_result_ref_error_code=missing_ref_error,
            )
        if not observations:
            raise AssertionError("n4_fresh_run_get_lost_successful_n5_observation")
        successful = observations[0]
        failed = checkpoint.get("failed_branches", [])
        if len(failed) != 1:
            raise AssertionError("n4_fresh_run_get_missing_single_sibling_failure")
        actual_failure = failed[0]
        if actual_failure.get("error_code") != actual_failure_code:
            raise AssertionError("n4_sibling_failure_receipt_not_actual_controlled_failure")
        if (
            len(child_attempts) != len(completed_child_profile_ids) + len(failed_child_profile_ids)
            or len(successful_child_runs) != len(completed_child_profile_ids)
            or set(completed_child_profile_ids) & set(failed_child_profile_ids)
            or set(child_attempts)
            != set(completed_child_profile_ids) | set(failed_child_profile_ids)
        ):
            raise AssertionError("n4_controlled_child_attempts_incomplete")
        if expected_failure_code != actual_failure.get("error_code"):
            raise AssertionError("n4_failure_oracle_does_not_match_actual_projection")
        result_ref = ArtifactRef.model_validate(successful["simulation_result_ref"])

        absent_id = "sha256:" + "0" * 64
        if absent_id == str(result_ref.artifact_id):
            absent_id = "sha256:" + "1" * 64
        absent_ref_fields = result_ref.model_dump(mode="python")
        absent_ref_fields["artifact_id"] = ArtifactID.model_validate(absent_id)
        absent_ref = type(result_ref).model_validate(absent_ref_fields)
        try:
            load_joint_simulation_result(
                absent_ref,
                store=prepared.runtime_api_context.store,
                expected_world_model_record_content_hash=(
                    successful["world_model_record_content_hash"]
                ),
                expected_atom_ids=tuple(successful["atom_ids"]),
                expected_selected_outcomes=tuple(successful["selected_outcomes"]),
            )
        except GenerationCycleError as exc:
            missing_ref_error = exc.code
        else:
            raise AssertionError("missing_n5_result_ref_was_not_refused")
        if missing_ref_error != "joint_simulation_result_unavailable":
            raise AssertionError("missing_n5_result_ref_refusal_code_mismatch")

        corrupt_projection: dict[str, Any] | None = None
        incomplete_projection: dict[str, Any] | None = None
        if exercise_projection_controls:
            with tenant_scope(
                None,
                tenant_id=prepared.tenant_id,
                cell_id=prepared.cell_id,
            ):
                blob_path, _manifest_path = service._artifact_store._paths(
                    ArtifactID.model_validate(result_ref.artifact_id)
                )
                original_blob = blob_path.read_bytes()
                try:
                    blob_path.write_bytes(b"controlled-corrupt-result")
                    _emit_served_phase(
                        phase_callback,
                        "sibling.corrupt_get.start",
                        job_id=job_id,
                        run_id=run_id,
                    )
                    corrupt_response = client.get(f"/api/v1/runs/{run_id}")
                    _emit_served_phase(
                        phase_callback,
                        "sibling.corrupt_get.complete",
                        job_id=job_id,
                        run_id=run_id,
                    )
                    if corrupt_response.status_code != 200:
                        raise AssertionError("n4_corrupt_result_get_http_failure")
                    corrupt_projection = corrupt_response.json()["run"]["generic_cycle_simulation"]
                    corrupt_selected_ref_seen = any(
                        row["simulation_result_ref"] == successful["simulation_result_ref"]
                        for row in corrupt_projection["n5_observations"]
                    )
                    corrupt_state = {
                        "child_profile_status": corrupt_projection["child_profile_status"],
                        "checkpoint_matches": (
                            corrupt_projection["recursive_cycle_checkpoint"] == checkpoint
                        ),
                        "n5_limitation_code": corrupt_projection["n5_limitation_code"],
                        "selected_result_ref_seen": corrupt_selected_ref_seen,
                        "observation_statuses": tuple(
                            row["status"] for row in corrupt_projection["n5_observations"]
                        ),
                        "observation_node_refs": tuple(
                            row["node_ref"] for row in corrupt_projection["n5_observations"]
                        ),
                        "observation_result_refs": tuple(
                            row["simulation_result_ref"]
                            for row in corrupt_projection["n5_observations"]
                        ),
                        "observation_body_statuses": tuple(
                            row["simulation_result_body_status"]
                            for row in corrupt_projection["n5_observations"]
                        ),
                        "observation_body_limitations": tuple(
                            row["simulation_result_body_limitation_code"]
                            for row in corrupt_projection["n5_observations"]
                        ),
                        "observation_body_present": tuple(
                            row["simulation_result_body"] is not None
                            for row in corrupt_projection["n5_observations"]
                        ),
                        "owner_join_statuses": tuple(
                            row["n5_owner_join_status"]
                            for row in corrupt_projection["n5_observations"]
                        ),
                        "owner_join_limitations": tuple(
                            row["n5_owner_join_limitation_code"]
                            for row in corrupt_projection["n5_observations"]
                        ),
                        "n8_states": tuple(
                            (row["n8_status"], row["n8_lineage_status"], row["n8_limitation_code"])
                            for row in corrupt_projection["n5_observations"]
                        ),
                        "n8_value_refs": tuple(
                            row["n8_value_ref"] for row in corrupt_projection["n5_observations"]
                        ),
                        "publication_authority": corrupt_projection["publication_authority"],
                        "unresolved_child_checkpoint_refs": tuple(
                            checkpoint.get("pending_frontier", ())
                        )
                        + tuple(
                            row["failed_branch_ref"]
                            for row in checkpoint.get("failed_branches", ())
                        ),
                        "authority_blockers": tuple(
                            row["authority_blockers"]
                            for row in corrupt_projection["n5_observations"]
                        ),
                    }
                    if (
                        corrupt_state["child_profile_status"] != "resolved"
                        or not corrupt_state["checkpoint_matches"]
                        or corrupt_state["publication_authority"] is not False
                        or not (
                            corrupt_state["n5_limitation_code"]
                            == "n5_execution_request_provenance_conflict"
                            or (
                                corrupt_state["n5_limitation_code"]
                                == "generic_n5_sibling_checkpoint_not_established"
                                and corrupt_state["unresolved_child_checkpoint_refs"]
                                and not set(
                                    corrupt_state["unresolved_child_checkpoint_refs"]
                                ).intersection(corrupt_state["observation_node_refs"])
                            )
                        )
                        or not corrupt_state["selected_result_ref_seen"]
                        or corrupt_state["observation_statuses"] != ("simulation_blocked",)
                        or corrupt_state["observation_body_statuses"] != ("not_established",)
                        or corrupt_state["observation_body_limitations"]
                        != ("generic_n5_result_body_request_binding_not_established",)
                        or corrupt_state["observation_body_present"] != (False,)
                        or corrupt_state["owner_join_statuses"] != ("invalid",)
                        or corrupt_state["owner_join_limitations"]
                        != ("joint_simulation_result_integrity_invalid",)
                        or corrupt_state["n8_states"]
                        != (
                            (
                                "value_blocked",
                                "not_established",
                                "n5_execution_request_provenance_conflict",
                            ),
                        )
                        or corrupt_state["n8_value_refs"] != (None,)
                        or not all(
                            "n5_execution_request_provenance_conflict" in blockers
                            for blockers in corrupt_state["authority_blockers"]
                        )
                    ):
                        raise AssertionError(
                            f"n4_corrupt_result_control_not_fail_closed:{corrupt_state!r}"
                        )
                finally:
                    blob_path.write_bytes(original_blob)

            _emit_served_phase(
                phase_callback,
                "sibling.restored_get.start",
                job_id=job_id,
                run_id=run_id,
            )
            restored_response = client.get(f"/api/v1/runs/{run_id}")
            _emit_served_phase(
                phase_callback,
                "sibling.restored_get.complete",
                job_id=job_id,
                run_id=run_id,
            )
            if restored_response.status_code != 200:
                raise AssertionError("n4_restored_result_get_http_failure")
            restored_projection = restored_response.json()["run"]["generic_cycle_simulation"]
            if not any(
                row["simulation_result_ref"] == successful["simulation_result_ref"]
                for row in restored_projection["n5_observations"]
            ):
                raise AssertionError("n4_corrupt_control_did_not_restore_selected_bytes")

            # Keep the persisted run/checkpoint and its N5 reference markers, but
            # remove the selected result bytes. The fresh reader must derive the
            # limitation from the missing CAS payload rather than trusting refs.
            blob_path.unlink()
            try:
                _emit_served_phase(
                    phase_callback,
                    "sibling.removed_result_get.start",
                    job_id=job_id,
                    run_id=run_id,
                )
                removed_response = client.get(f"/api/v1/runs/{run_id}")
                _emit_served_phase(
                    phase_callback,
                    "sibling.removed_result_get.complete",
                    job_id=job_id,
                    run_id=run_id,
                )
                if removed_response.status_code != 200:
                    raise AssertionError("n4_removed_result_get_http_failure")
                removed_projection = removed_response.json()["run"]["generic_cycle_simulation"]
                removed_state = {
                    "checkpoint_matches": removed_projection["recursive_cycle_checkpoint"]
                    == checkpoint,
                    "n5_limitation_code": removed_projection["n5_limitation_code"],
                    "publication_authority": removed_projection["publication_authority"],
                    "observation_statuses": tuple(
                        row["status"] for row in removed_projection["n5_observations"]
                    ),
                    "observation_node_refs": tuple(
                        row["node_ref"] for row in removed_projection["n5_observations"]
                    ),
                    "observation_result_refs": tuple(
                        row["simulation_result_ref"]
                        for row in removed_projection["n5_observations"]
                    ),
                    "body_states": tuple(
                        (
                            row["simulation_result_body"] is not None,
                            row["simulation_result_body_status"],
                            row["simulation_result_body_limitation_code"],
                        )
                        for row in removed_projection["n5_observations"]
                    ),
                    "owner_join_states": tuple(
                        (row["n5_owner_join_status"], row["n5_owner_join_limitation_code"])
                        for row in removed_projection["n5_observations"]
                    ),
                    "n8_states": tuple(
                        (row["n8_status"], row["n8_lineage_status"], row["n8_value_ref"])
                        for row in removed_projection["n5_observations"]
                    ),
                    "unresolved_child_checkpoint_refs": tuple(
                        checkpoint.get("pending_frontier", ())
                    )
                    + tuple(
                        row["failed_branch_ref"] for row in checkpoint.get("failed_branches", ())
                    ),
                }
                if (
                    not removed_state["checkpoint_matches"]
                    or not (
                        removed_state["n5_limitation_code"]
                        == "generic_n5_persisted_lineage_not_established"
                        or (
                            removed_state["n5_limitation_code"]
                            == "generic_n5_sibling_checkpoint_not_established"
                            and removed_state["unresolved_child_checkpoint_refs"]
                            and not set(
                                removed_state["unresolved_child_checkpoint_refs"]
                            ).intersection(removed_state["observation_node_refs"])
                        )
                    )
                    or removed_state["publication_authority"] is not False
                    or removed_state["observation_statuses"]
                    or removed_state["observation_result_refs"]
                    or any(
                        ref == successful["simulation_result_ref"]
                        for ref in removed_state["observation_result_refs"]
                    )
                ):
                    raise AssertionError(
                        f"n4_removed_result_control_not_fail_closed:{removed_state!r}"
                    )
            finally:
                blob_path.write_bytes(original_blob)

            _emit_served_phase(
                phase_callback,
                "sibling.removed_result_restored_get.start",
                job_id=job_id,
                run_id=run_id,
            )
            restored_after_removal = client.get(f"/api/v1/runs/{run_id}")
            _emit_served_phase(
                phase_callback,
                "sibling.removed_result_restored_get.complete",
                job_id=job_id,
                run_id=run_id,
            )
            if restored_after_removal.status_code != 200 or not any(
                row["simulation_result_ref"] == successful["simulation_result_ref"]
                for row in restored_after_removal.json()["run"]["generic_cycle_simulation"][
                    "n5_observations"
                ]
            ):
                raise AssertionError("n4_removed_result_control_did_not_restore_selected_bytes")

            indexed_run = prepared.runtime_api_context.run_index.get_run(run_id)
            if indexed_run is None:
                raise AssertionError("n4_run_index_entry_missing_for_child_control")
            compiled_ref = next(
                ref
                for ref in indexed_run.details.root_artifacts
                if ref.kind == "runtime.compiled_recursive_generation_cycle"
            )
            incomplete_compiled_ref, incomplete_set_ref = (
                _persist_compiled_run_with_incomplete_child_set(
                    store=prepared.runtime_api_context.store,
                    compiled_ref=compiled_ref,
                    tenant_id=prepared.tenant_id,
                    cell_id=prepared.cell_id,
                )
            )
            original_get_run_metadata = prepared.runtime_api_context.run_index.get_run_metadata
            live_reader_incomplete_compiled_refs: list[ArtifactRef] = []
            with monkeypatch.context() as index_scope:

                def run_with_incomplete_child_set(run_id_arg: str) -> Any:
                    indexed = original_get_run_metadata(run_id_arg)
                    if run_id_arg != run_id or indexed is None:
                        return indexed
                    matching_compiled_roots = tuple(
                        ref for ref in indexed.details.root_artifacts if ref == compiled_ref
                    )
                    if len(matching_compiled_roots) != 1:
                        raise AssertionError("n4_incomplete_child_control_compiled_root_missing")
                    altered_roots = tuple(
                        incomplete_compiled_ref if ref == compiled_ref else ref
                        for ref in indexed.details.root_artifacts
                    )
                    live_reader_incomplete_compiled_refs.append(
                        next(ref for ref in altered_roots if ref == incomplete_compiled_ref)
                    )
                    return dataclasses.replace(
                        indexed,
                        details=indexed.details.model_copy(
                            update={"root_artifacts": altered_roots}
                        ),
                    )

                index_scope.setattr(
                    prepared.runtime_api_context.run_index,
                    "get_run_metadata",
                    run_with_incomplete_child_set,
                )
                _emit_served_phase(
                    phase_callback,
                    "sibling.incomplete_profile_get.start",
                    job_id=job_id,
                    run_id=run_id,
                )
                incomplete_response = client.get(f"/api/v1/runs/{run_id}")
                _emit_served_phase(
                    phase_callback,
                    "sibling.incomplete_profile_get.complete",
                    job_id=job_id,
                    run_id=run_id,
                )
            if incomplete_response.status_code != 200:
                raise AssertionError("n4_incomplete_child_profile_get_http_failure")
            incomplete_projection = incomplete_response.json()["run"]["generic_cycle_simulation"]
            incomplete_state = {
                "child_profile_status": incomplete_projection["child_profile_status"],
                "child_profile_limitation_code": incomplete_projection[
                    "child_profile_limitation_code"
                ],
                "child_profile_set_ref": incomplete_projection["child_profile_set_ref"],
                "n5_limitation_code": incomplete_projection["n5_limitation_code"],
                "n5_observations": incomplete_projection["n5_observations"],
                "checkpoint_matches": incomplete_projection["recursive_cycle_checkpoint"]
                == checkpoint,
                "publication_authority": incomplete_projection["publication_authority"],
            }
            if not live_reader_incomplete_compiled_refs or any(
                ref != incomplete_compiled_ref for ref in live_reader_incomplete_compiled_refs
            ):
                raise AssertionError(
                    "n4_incomplete_child_control_altered_compiled_ref_not_selected_by_live_reader"
                )
            if ArtifactRef.model_validate(incomplete_state["child_profile_set_ref"]) != (
                incomplete_set_ref
            ):
                raise AssertionError(
                    "n4_incomplete_child_control_altered_set_ref_not_selected_by_projection"
                )
            if (
                incomplete_state["child_profile_status"] != "not_established"
                or incomplete_state["child_profile_limitation_code"]
                != "generic_n4_child_profile_set_reference_not_established"
                or incomplete_state["child_profile_set_ref"]["artifact_id"]
                != str(incomplete_set_ref.artifact_id)
                or incomplete_state["n5_observations"]
                or not incomplete_state["checkpoint_matches"]
                or incomplete_state["publication_authority"] is not False
            ):
                raise AssertionError(
                    f"n4_incomplete_child_profile_control_not_fail_closed:{incomplete_state!r}"
                )

    return N4ServedRunReceipt(
        accepted_payload=accepted,
        job_id=accepted["job_id"],
        job_state=job.state,
        control_run_id=control_run_id,
        run_id=run_id,
        failure_code=str(actual_failure["error_code"]),
        failure_message=str(actual_failure["error_message"]),
        get_payload=get_payload,
        projection=projection,
        successful_observation=successful,
        n5_result_ref=result_ref,
        checkpoint=checkpoint,
        actual_sibling_failure=actual_failure,
        child_attempt_profile_ids=tuple(child_attempts),
        completed_child_profile_ids=tuple(completed_child_profile_ids),
        failed_child_profile_ids=tuple(failed_child_profile_ids),
        successful_child_runs=tuple(successful_child_runs),
        corrupt_projection=corrupt_projection,
        incomplete_profile_projection=incomplete_projection,
        missing_result_ref_error_code=missing_ref_error,
    )


async def run_n4_budget_stop_worker_and_get(
    *,
    client: Any,
    app: Any,
    prepared: PreparedGenericN4ServedReplay,
    controlled_candidate_gateway: Any,
    run_budget_usd: float = 0.0,
    phase_callback: Any | None = None,
) -> N4BudgetStopRunReceipt:
    """POST a run-budget request and read the worker result through GET.

    The default zero budget preserves the existing control. A finite budget can
    exercise persisted producer spend in the same served run. The canonical N6
    scheduler and recursive controller produce the terminal; this helper does
    not patch the controller or fabricate checkpoint fields.
    """
    from polisyos.runtime.quality.cycle_substrate import VerifiedNLJobBudgetScope
    from polisyos.runtime.quality.recursive_generation_cycle import (
        RecursiveGenerationCycleController,
        RecursiveGenerationCyclePartialRunV2,
    )
    from tests._helpers.control_worker import dispatch_one_control_job

    service = app.state._control_service
    expected_stages = 1 if run_budget_usd == 0 else 2
    budget_stops: list[tuple[VerifiedNLJobBudgetScope, RecursiveGenerationCyclePartialRunV2]] = []
    budget_checks: list[Any] = []
    run_controller = RecursiveGenerationCycleController.run

    async def observe_budget_stop(controller: Any, *args: Any, **kwargs: Any) -> Any:
        result = await run_controller(controller, *args, **kwargs)
        scope = kwargs.get("physical_n5_budget_scope")
        if (
            type(result) is RecursiveGenerationCyclePartialRunV2
            and type(scope) is VerifiedNLJobBudgetScope
        ):
            # Recursive runs have their own graph-derived ID, distinct from
            # the control job ID and the physical budget owner.
            from polisyos.runtime.quality.cycle_substrate import cycle_job_design_problem_ref

            graph = args[0]
            assert result.recursive_graph == graph
            assert result.run_id == f"recursive:{graph.graph_id}"
            assert result.root_node_ref == graph.root_design_ref
            assert result.root_design_problem_ref == cycle_job_design_problem_ref(
                kwargs["problems_by_node"][graph.root_design_ref]
            )
            budget_stops.append((scope, result))
        return result

    def verified_budget_stop(job: Any) -> bool:
        budget_checks.append(job)
        if len(budget_stops) != 1:
            return False
        scope, partial = budget_stops[0]
        return (
            (scope.job_id, scope.run_id, scope.tenant_id, scope.cell_id)
            == (job.job_id, job.run_id, job.tenant_id, job.cell_id)
            and scope.run_budget_usd == Decimal(str(run_budget_usd))
            and partial.traversal_status == "budget_stopped"
            and partial.traversal_stop_reason == "child_budget_exhausted"
            and partial.budget_stop_node_ref not in partial.frontier_node_refs
            and len(partial.leaf_nodes) == expected_stages
            and len(partial.frontier_node_refs) == len(prepared.children) - expected_stages
        )

    request_json = {
        **_selected_generic_n4_request_json(
            service=service,
            prepared=prepared,
            controlled_candidate_gateway=controlled_candidate_gateway,
            expected_partial_child_stages=expected_stages,
            partial_budget_check=verified_budget_stop,
        ),
        "run_budget_usd": run_budget_usd,
    }
    _emit_served_phase(phase_callback, "budget.post.start")
    response = client.post(
        "/api/v1/control/runs/nl",
        headers={"Idempotency-Key": uuid.uuid4().hex},
        json=request_json,
    )
    if response.status_code != 200:
        raise AssertionError(f"n4_budget_post_failed:{response.text}")
    accepted = response.json()
    if accepted.get("status") != "accepted":
        raise AssertionError("n4_budget_post_not_accepted")
    job_id = str(accepted["job_id"])
    _emit_served_phase(phase_callback, "budget.post.accepted", job_id=job_id)
    _emit_served_phase(phase_callback, "budget.dispatch.start", job_id=job_id)
    with pytest.MonkeyPatch.context() as scoped:
        scoped.setattr(RecursiveGenerationCycleController, "run", observe_budget_stop)
        dispatched = dispatch_one_control_job(
            store=service._control_store,
            handler=service._process_control_job,
            expected_job_id=accepted["job_id"],
        )
    _emit_served_phase(phase_callback, "budget.dispatch.complete", job_id=job_id)
    if dispatched != accepted["job_id"]:
        raise AssertionError("n4_budget_control_job_not_dispatched")
    job = service._control_store.get_job(accepted["job_id"])
    if job is None or job.state != "completed":
        raise AssertionError(
            "n4_budget_control_job_not_completed:"
            f"checks={len(budget_checks)}; stops={[(a.run_budget_usd, len(b.leaf_nodes), len(b.frontier_node_refs)) for a, b in budget_stops]!r}; "
            f"state={getattr(job, 'state', None)!r}; error={getattr(job, 'error_message', None)!r}"
        )
    # The same completed provider sequence without the actual budget
    # terminal must fail, even when all operation receipts are intact.
    from polisyos.core.llm import LLMSettlementOwnershipError

    (authenticated,) = budget_checks
    verify = service._local_nl_fixture.verify_complete
    assert verify is not None and authenticated.job_id == job_id
    (saved_stop,) = budget_stops
    budget_stops.clear()
    try:
        with pytest.raises(
            LLMSettlementOwnershipError, match="nl_local_fixture_simulation_incomplete"
        ):
            verify(authenticated)
    finally:
        budget_stops.append(saved_stop)
    verify(authenticated)
    _emit_served_phase(phase_callback, "budget.job_status_get.start", job_id=job_id)
    job_status_response = client.get(f"/api/v1/control/jobs/{accepted['job_id']}")
    _emit_served_phase(phase_callback, "budget.job_status_get.complete", job_id=job_id)
    if job_status_response.status_code != 200:
        raise AssertionError(f"n4_budget_control_job_get_failed:{job_status_response.text}")
    job_status_payload = job_status_response.json()
    job_progress = job_status_payload.get("progress")
    if (
        job_status_payload.get("job_id") != accepted["job_id"]
        or job_status_payload.get("state") != "completed"
        or not isinstance(job_progress, dict)
        or job_progress.get("recursive_budget_resolution")
        != job.progress.get("recursive_budget_resolution")
    ):
        raise AssertionError("n4_budget_control_job_get_not_bound_to_persisted_resolution")
    control_run_id = str(job.run_id or "")
    run_id = str(job.progress["core_run_id"])
    if not control_run_id or not run_id:
        raise AssertionError("n4_budget_control_and_core_run_ids_not_established")
    _emit_served_phase(phase_callback, "budget.fresh_run_get.start", job_id=job_id, run_id=run_id)
    get_response = client.get(f"/api/v1/runs/{run_id}")
    _emit_served_phase(
        phase_callback, "budget.fresh_run_get.complete", job_id=job_id, run_id=run_id
    )
    if get_response.status_code != 200:
        raise AssertionError(f"n4_budget_fresh_get_failed:{get_response.text}")
    get_payload = get_response.json()
    run_payload = get_payload.get("run")
    if not isinstance(run_payload, dict):
        raise AssertionError("n4_budget_fresh_get_run_missing")
    indexed_run = prepared.runtime_api_context.run_index.get_run_metadata(run_id)
    if (
        run_payload.get("run_id") != run_id
        or run_payload.get("control_job_id") != job_id
        or indexed_run.run_id != run_id
        or indexed_run.details.run_id != run_id
        or indexed_run.details.control_job_id != job_id
    ):
        raise AssertionError("n4_budget_control_and_physical_run_identity_join_mismatch")
    projection = run_payload.get("generic_cycle_simulation")
    if not isinstance(projection, dict):
        raise AssertionError("n4_budget_fresh_get_projection_missing")
    checkpoint = projection.get("recursive_cycle_checkpoint")
    if not isinstance(checkpoint, dict):
        raise AssertionError("n4_budget_fresh_get_checkpoint_missing")
    bindings = projection.get("child_profile_bindings")
    if not isinstance(bindings, list):
        raise AssertionError("n4_budget_child_profile_bindings_missing")
    child_node_refs = tuple(
        sorted(
            str(binding["node_ref"])
            for binding in bindings
            if isinstance(binding, dict) and isinstance(binding.get("node_ref"), str)
        )
    )
    expected_child_count = len(prepared.children)
    if (
        expected_child_count < 1
        or len(child_node_refs) != expected_child_count
        or len(set(child_node_refs)) != expected_child_count
    ):
        raise AssertionError("n4_budget_child_profile_denominator_mismatch")
    return N4BudgetStopRunReceipt(
        accepted_payload=accepted,
        job_id=str(accepted["job_id"]),
        job_state=str(job.state),
        control_run_id=control_run_id,
        run_id=run_id,
        get_payload=get_payload,
        job_status_payload=job_status_payload,
        projection=projection,
        checkpoint=checkpoint,
        child_node_refs=child_node_refs,
    )
