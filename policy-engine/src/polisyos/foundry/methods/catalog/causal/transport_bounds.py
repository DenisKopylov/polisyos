"""Public causal transport bounds module API."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.foundry.methods.catalog.causal.lp_bounds import auto_bounds
from polisyos.ir.analytics.causal_graph import graph_content_sha256
from polisyos.ir.analytics.partial_identification import (
    BoundMethod,
    BoundSoundnessLevel,
    PartialIdentificationResult,
    compute_manski_bounds,
)
from polisyos.ir.analytics.transportability import SelectionDiagram


class TargetPopulationStratumBound(BaseModel):
    """Candidate effect interval and target mass for one joint population cell."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    joint_cell: dict[str, str] = Field(min_length=1)
    target_weight_lower: float = Field(ge=0.0, le=1.0)
    target_weight_upper: float = Field(ge=0.0, le=1.0)
    effect_lower: float = Field(ge=-1.0, le=1.0)
    effect_upper: float = Field(ge=-1.0, le=1.0)
    effect_basis: Literal["source_transport_rule", "target_effect_evidence", "unsupported"]
    target_assignment_mechanism_id: str = Field(min_length=1)
    effect_assignment_mechanism_id: str | None = Field(default=None, min_length=1)
    source_effect_assignment_mechanism_id: str | None = Field(
        default=None,
        min_length=1,
        description="Source assignment under which the cited effect was estimated.",
    )
    source_effect_evidence_ref: str | None = Field(default=None, min_length=1)
    transport_rule_ref: str | None = Field(default=None, min_length=1)
    target_effect_evidence_ref: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _validate_effect_basis(self) -> TargetPopulationStratumBound:
        if any(
            value is not None and not value.strip()
            for value in (
                self.target_assignment_mechanism_id,
                self.effect_assignment_mechanism_id,
                self.source_effect_assignment_mechanism_id,
                self.source_effect_evidence_ref,
                self.transport_rule_ref,
                self.target_effect_evidence_ref,
            )
        ):
            raise ValueError("target_population_effect_binding_blank")
        if (
            self.effect_basis != "source_transport_rule"
            and self.source_effect_assignment_mechanism_id is not None
        ):
            raise ValueError("only_transport_rule_can_declare_source_assignment")
        if self.target_weight_lower > self.target_weight_upper:
            raise ValueError("target_population_weight_interval_reversed")
        if self.effect_lower > self.effect_upper:
            raise ValueError("target_population_effect_interval_reversed")
        if self.effect_basis == "source_transport_rule":
            if not (
                self.effect_assignment_mechanism_id
                and self.source_effect_evidence_ref
                and self.transport_rule_ref
            ):
                raise ValueError("transported_source_effect_requires_rule_and_source_evidence")
            if self.target_effect_evidence_ref is not None:
                raise ValueError("transported_source_effect_cannot_claim_target_evidence")
        elif self.effect_basis == "target_effect_evidence":
            if not (self.effect_assignment_mechanism_id and self.target_effect_evidence_ref):
                raise ValueError("target_effect_evidence_requires_mechanism_binding")
            if self.source_effect_evidence_ref is not None or self.transport_rule_ref is not None:
                raise ValueError("target_effect_evidence_cannot_claim_source_transport_rule")
        elif (
            self.effect_lower != -1.0
            or self.effect_upper != 1.0
            or self.effect_assignment_mechanism_id is not None
            or self.source_effect_evidence_ref is not None
            or self.transport_rule_ref is not None
            or self.target_effect_evidence_ref is not None
        ):
            raise ValueError(
                "unsupported_target_stratum_requires_uninformative_binary_effect_bounds"
            )
        return self


class TargetPopulationTransportProfile(BaseModel):
    """Candidate, content-bound population profile for subgroup transport bounds.

    The profile carries caller-declared evidence references. It does not verify
    their content or authority; consumers must retain that limitation.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["target_population_transport_profile.v1"] = (
        "target_population_transport_profile.v1"
    )
    query_treatment: str = Field(min_length=1)
    query_outcome: str = Field(min_length=1)
    intervention_unit: str = Field(min_length=1)
    source_context_id: str = Field(min_length=1)
    target_context_id: str = Field(min_length=1)
    source_graph_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_assignment_mechanism_id: str = Field(min_length=1)
    effect_scale: Literal["binary_probability_difference"]
    dimensions: dict[str, tuple[str, ...]] = Field(min_length=1)
    strata: tuple[TargetPopulationStratumBound, ...] = Field(min_length=1, max_length=4096)
    population_weight_evidence_ref: str | None = Field(default=None, min_length=1)
    evidence_authority: Literal["consumer_asserted"] = "consumer_asserted"

    @model_validator(mode="after")
    def _validate_joint_cells(self) -> TargetPopulationTransportProfile:
        if not self.dimensions or not self.strata:
            raise ValueError("target_population_profile_requires_dimensions_and_strata")
        if any(not name.strip() or not values for name, values in self.dimensions.items()):
            raise ValueError("target_population_dimension_names_and_values_must_be_nonblank")
        if any(
            len(values) != len(set(values)) or any(not value.strip() for value in values)
            for values in self.dimensions.values()
        ):
            raise ValueError("target_population_dimension_values_must_be_unique_and_nonblank")
        if math.prod(len(values) for values in self.dimensions.values()) > 1_000_000:
            raise ValueError("target_population_joint_dimension_product_exceeds_limit")
        expected_names = set(self.dimensions)
        seen: set[tuple[tuple[str, str], ...]] = set()
        for stratum in self.strata:
            if set(stratum.joint_cell) != expected_names:
                raise ValueError("target_population_stratum_must_bind_every_joint_dimension")
            if any(
                value not in self.dimensions[name] for name, value in stratum.joint_cell.items()
            ):
                raise ValueError("target_population_stratum_has_unknown_joint_cell_value")
            identity = tuple(sorted(stratum.joint_cell.items()))
            if identity in seen:
                raise ValueError("target_population_joint_cell_is_duplicated")
            seen.add(identity)
        if math.prod(len(values) for values in self.dimensions.values()) < len(seen):
            raise ValueError("target_population_joint_cell_count_exceeds_declared_dimensions")
        return self


def _extract_arrays(data: Mapping[str, Any] | None) -> tuple[np.ndarray, np.ndarray] | None:
    if data is None:
        return None
    outcome = data.get("outcome")
    treatment = data.get("treatment")
    if outcome is None or treatment is None:
        return None
    y = np.asarray(outcome, dtype=float).reshape(-1)
    t = np.asarray(treatment, dtype=float).reshape(-1)
    if y.size == 0 or t.size == 0 or y.size != t.size:
        return None
    finite = np.isfinite(y) & np.isfinite(t)
    if not np.any(finite):
        return None
    y = y[finite]
    t = t[finite]
    if y.size == 0 or t.size == 0:
        return None
    return y, t


def _resolved_count(
    selection_diagram: SelectionDiagram, constraints: Mapping[str, Any] | None
) -> int:
    if not constraints:
        return 0
    resolved = constraints.get("resolved_s_nodes") or constraints.get("eliminated_s_nodes")
    if resolved is None:
        return 0
    if isinstance(resolved, int):
        return max(0, resolved)
    if isinstance(resolved, (list, tuple, set, frozenset)):
        return len(resolved)
    return 0


def _manski_like_pid(data: Mapping[str, Any] | None) -> PartialIdentificationResult:
    arrays = _extract_arrays(data)
    if arrays is None:
        return PartialIdentificationResult(
            method=BoundMethod.MANSKI,
            lower_bound=-1.0,
            upper_bound=1.0,
            confidence=0.05,
            assumptions_used=["worst_case_transport_ignorance"],
            bounds_type="manski",
            display_label="Worst-case transport ignorance bounds",
        )
    outcome, treatment = arrays
    treated = treatment > 0.5
    if not np.any(treated) or not np.any(~treated):
        support = float(np.max(outcome) - np.min(outcome)) if outcome.size else 1.0
        support = max(support, 1.0)
        return PartialIdentificationResult(
            method=BoundMethod.MANSKI,
            lower_bound=-support,
            upper_bound=support,
            confidence=0.05,
            assumptions_used=["worst_case_transport_ignorance", "degenerate_treatment_support"],
            bounds_type="manski",
            display_label="Worst-case transport ignorance bounds",
        )
    pid = compute_manski_bounds(
        outcome_conditioned=np.array(
            [
                float(np.mean(outcome[~treated])),
                float(np.mean(outcome[treated])),
            ]
        ),
        treatment_probs=np.array(
            [
                float(np.mean(~treated)),
                float(np.mean(treated)),
            ]
        ),
        outcome_support=(float(np.min(outcome)), float(np.max(outcome))),
    )
    return pid.model_copy(
        update={
            "assumptions_used": ["worst_case_transport_ignorance", *pid.assumptions_used],
            "display_label": "Worst-case transport ignorance bounds",
        }
    )


def _component_bounds(
    data: Mapping[str, Any] | None,
    *,
    constraints: Mapping[str, Any] | None,
) -> PartialIdentificationResult | None:
    arrays = _extract_arrays(data)
    if arrays is None:
        return None
    outcome, treatment = arrays
    return auto_bounds(
        outcome=outcome,
        treatment=treatment,
        constraints=constraints,
    )


def _convex_relaxation(
    informative: PartialIdentificationResult,
    ignorance: PartialIdentificationResult,
    *,
    informative_weight: float,
) -> tuple[float, float]:
    w = float(np.clip(informative_weight, 0.0, 1.0))
    lower = w * informative.lower_bound + (1.0 - w) * ignorance.lower_bound
    upper = w * informative.upper_bound + (1.0 - w) * ignorance.upper_bound
    return float(lower), float(upper)


def _intersect_or_envelope(
    base_interval: tuple[float, float],
    other: PartialIdentificationResult | None,
) -> tuple[tuple[float, float], bool]:
    if other is None:
        return base_interval, False
    lower = max(base_interval[0], other.lower_bound)
    upper = min(base_interval[1], other.upper_bound)
    if lower <= upper:
        return (float(lower), float(upper)), False
    return (
        (
            float(min(base_interval[0], other.lower_bound)),
            float(max(base_interval[1], other.upper_bound)),
        ),
        True,
    )


def _combine_methods(*results: PartialIdentificationResult | None) -> str:
    labels = []
    for idx, result in enumerate(results):
        if result is None:
            continue
        labels.append(f"p{idx + 1}:{result.discretization_method or result.method.value}")
    return "|".join(labels) if labels else "transport_relaxation"


def _linear_box_simplex_extreme(
    rows: list[tuple[float, float]],
    coefficients: list[float],
    *,
    maximize: bool,
) -> float:
    """Optimize a linear contrast over bounded weights summing to one."""
    if len(rows) != len(coefficients) or not rows:
        raise ValueError("target_population_weight_and_effect_rows_must_align")
    lower_total = sum(lower for lower, _ in rows)
    upper_total = sum(upper for _, upper in rows)
    if lower_total > 1.0 + 1e-9 or upper_total < 1.0 - 1e-9:
        raise ValueError("target_population_weight_intervals_have_no_simplex_solution")

    weights = [lower for lower, _ in rows]
    remaining = max(0.0, 1.0 - lower_total)
    order = sorted(
        range(len(rows)),
        key=lambda idx: coefficients[idx],
        reverse=maximize,
    )
    for idx in order:
        capacity = max(0.0, rows[idx][1] - weights[idx])
        allocation = min(capacity, remaining)
        weights[idx] += allocation
        remaining -= allocation
        if remaining <= 1e-12:
            break
    if remaining > 1e-8:
        raise ValueError("target_population_weight_intervals_have_no_simplex_solution")
    return float(sum(weight * coefficient for weight, coefficient in zip(weights, coefficients)))


def _target_population_profile_bounds(
    profile: TargetPopulationTransportProfile,
) -> PartialIdentificationResult:
    """Compute sharp aggregate bounds while retaining supported joint-cell effects."""
    cell_count = math.prod(len(values) for values in profile.dimensions.values())
    missing_cell_count = cell_count - len(profile.strata)
    rows: list[tuple[float, float]] = []
    lower_effects: list[float] = []
    upper_effects: list[float] = []
    effect_coverage_coefficients: list[float] = []
    transport_coverage_coefficients: list[float] = []
    independent_effect_coverage_coefficients: list[float] = []
    strata_metadata: list[dict[str, object]] = []
    for stratum in sorted(
        profile.strata,
        key=lambda item: tuple(sorted(item.joint_cell.items())),
    ):
        assignment_matches = (
            stratum.effect_assignment_mechanism_id == stratum.target_assignment_mechanism_id
        )
        source_matches = (
            stratum.effect_basis != "source_transport_rule"
            or stratum.source_effect_assignment_mechanism_id
            == profile.source_assignment_mechanism_id
        )
        supported = stratum.effect_basis != "unsupported" and assignment_matches and source_matches
        effect_lower, effect_upper = (
            (stratum.effect_lower, stratum.effect_upper) if supported else (-1.0, 1.0)
        )
        transported = supported and stratum.effect_basis == "source_transport_rule"
        independently_observed = supported and stratum.effect_basis == "target_effect_evidence"
        rows.append((stratum.target_weight_lower, stratum.target_weight_upper))
        lower_effects.append(effect_lower)
        upper_effects.append(effect_upper)
        effect_coverage_coefficients.append(1.0 if supported else 0.0)
        transport_coverage_coefficients.append(1.0 if transported else 0.0)
        independent_effect_coverage_coefficients.append(1.0 if independently_observed else 0.0)
        strata_metadata.append(
            {
                "joint_cell": dict(sorted(stratum.joint_cell.items())),
                "target_weight_interval": [
                    stratum.target_weight_lower,
                    stratum.target_weight_upper,
                ],
                "effect_interval": [effect_lower, effect_upper],
                "declared_effect_basis": stratum.effect_basis,
                "effect_basis_applied": (
                    stratum.effect_basis if supported else "unsupported_assignment_or_effect"
                ),
                "transport_rule_applied": transported,
                "independent_target_effect_applied": independently_observed,
                "target_assignment_mechanism_id": stratum.target_assignment_mechanism_id,
                "effect_assignment_mechanism_id": stratum.effect_assignment_mechanism_id,
                "source_effect_assignment_mechanism_id": stratum.source_effect_assignment_mechanism_id,
                "source_assignment_matches": source_matches
                if stratum.effect_basis == "source_transport_rule"
                else None,
                "evidence_refs": [
                    ref
                    for ref in (
                        stratum.source_effect_evidence_ref,
                        stratum.transport_rule_ref,
                        stratum.target_effect_evidence_ref,
                    )
                    if ref is not None
                ],
            }
        )

    if missing_cell_count:
        rows.append((0.0, 1.0))
        lower_effects.append(-1.0)
        upper_effects.append(1.0)
        effect_coverage_coefficients.append(0.0)
        transport_coverage_coefficients.append(0.0)
        independent_effect_coverage_coefficients.append(0.0)

    lower = _linear_box_simplex_extreme(rows, lower_effects, maximize=False)
    upper = _linear_box_simplex_extreme(rows, upper_effects, maximize=True)
    effect_coverage_interval = (
        _linear_box_simplex_extreme(rows, effect_coverage_coefficients, maximize=False),
        _linear_box_simplex_extreme(rows, effect_coverage_coefficients, maximize=True),
    )
    transport_coverage_interval = (
        _linear_box_simplex_extreme(rows, transport_coverage_coefficients, maximize=False),
        _linear_box_simplex_extreme(rows, transport_coverage_coefficients, maximize=True),
    )
    independent_effect_coverage_interval = (
        _linear_box_simplex_extreme(rows, independent_effect_coverage_coefficients, maximize=False),
        _linear_box_simplex_extreme(rows, independent_effect_coverage_coefficients, maximize=True),
    )
    profile_payload = profile.model_dump(mode="json")
    profile_payload["strata"] = sorted(
        profile_payload["strata"],
        key=lambda item: tuple(sorted(item["joint_cell"].items())),
    )
    profile_digest = hashlib.sha256(
        json.dumps(
            profile_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()
    metadata = {
        "profile_sha256": profile_digest,
        "evidence_authority": profile.evidence_authority,
        "verification_status": "not_established",
        "query_treatment": profile.query_treatment,
        "query_outcome": profile.query_outcome,
        "intervention_unit": profile.intervention_unit,
        "source_context_id": profile.source_context_id,
        "target_context_id": profile.target_context_id,
        "source_graph_sha256": profile.source_graph_sha256,
        "source_assignment_mechanism_id": profile.source_assignment_mechanism_id,
        "effect_scale": profile.effect_scale,
        "joint_dimensions": {
            name: list(values) for name, values in sorted(profile.dimensions.items())
        },
        "joint_cell_count": cell_count,
        "explicit_joint_cell_count": len(profile.strata),
        "missing_joint_cell_count": missing_cell_count,
        "target_coverage_interval": list(effect_coverage_interval),
        "transport_rule_coverage_interval": list(transport_coverage_interval),
        "independent_target_effect_coverage_interval": list(independent_effect_coverage_interval),
        "population_weight_evidence_ref": profile.population_weight_evidence_ref,
        "strata": strata_metadata,
        "missing_joint_cells": (
            {
                "target_weight_interval": [0.0, 1.0],
                "effect_interval": [-1.0, 1.0],
                "independence_assumed": False,
            }
            if missing_cell_count
            else None
        ),
    }
    return PartialIdentificationResult(
        method=BoundMethod.TRANSPORT_BOUNDS,
        lower_bound=lower,
        upper_bound=upper,
        confidence=0.35,
        assumptions_used=[
            "joint_target_population_strata",
            "binary_probability_difference_scale",
            "bounded_target_weights_sum_to_one",
            "unknown_joint_cells_keep_worst_case_effect_bounds",
            "target_assignment_mechanism_bound_per_stratum",
            "caller_asserted_evidence_references",
        ],
        assumptions_violated=[],
        bounds_type="sharp_lp",
        relaxation_gap=0.0,
        discretization_method="target_population_box_simplex_extrema",
        display_label="Target population partial transport bounds",
        soundness_level=BoundSoundnessLevel.ASSUMPTION_ONLY,
        solver_metadata={"target_population_transport": metadata},
    )


def transport_bounds(
    *,
    selection_diagram: SelectionDiagram,
    data_source: Mapping[str, Any] | None = None,
    data_target: Mapping[str, Any] | None = None,
    constraints: Mapping[str, Any] | None = None,
    target_population_profile: TargetPopulationTransportProfile | None = None,
) -> PartialIdentificationResult:
    """Selection-aware transport bounds built from valid partial-ID components.

    This routine deliberately avoids claiming an exact transport formula unless
    the selection diagram is fully resolved and every underlying component bound
    is itself exact.  With unresolved S-nodes it returns a convex relaxation
    between source-domain bounds and worst-case target ignorance, optionally
    intersected with target-domain partial identification when target data exist.
    """

    if target_population_profile is not None:
        if data_source is not None or data_target is not None or constraints:
            raise ValueError(
                "target_population_profile_cannot_be_mixed_with_unbound_population_inputs"
            )
        snapshot = TargetPopulationTransportProfile.model_validate(
            target_population_profile.model_dump(mode="json")
        )
        if (
            snapshot.source_context_id != selection_diagram.source_context.context_id
            or snapshot.target_context_id != selection_diagram.target_context.context_id
            or snapshot.source_graph_sha256 != graph_content_sha256(selection_diagram.base_graph)
        ):
            raise ValueError("target_population_profile_selection_diagram_binding_mismatch")
        if not {snapshot.query_treatment, snapshot.query_outcome}.issubset(
            selection_diagram.base_graph.nodes
        ):
            raise ValueError("target_population_profile_query_not_in_graph")
        if not set(snapshot.dimensions).issubset(selection_diagram.base_graph.nodes):
            raise ValueError("target_population_profile_effect_modifiers_not_in_graph")
        return _target_population_profile_bounds(snapshot)

    resolved = _resolved_count(selection_diagram, constraints)
    total_s = len(selection_diagram.s_nodes)
    unresolved = max(total_s - resolved, 0)
    informative_weight = 1.0 if total_s == 0 else float(resolved) / float(total_s)

    source_pid = _component_bounds(data_source, constraints=constraints)
    target_pid = _component_bounds(data_target, constraints=constraints)
    ignorance_pid = _manski_like_pid(data_target if data_target is not None else data_source)

    if source_pid is not None:
        relaxed_interval = _convex_relaxation(
            source_pid,
            ignorance_pid,
            informative_weight=informative_weight,
        )
    elif target_pid is not None:
        relaxed_interval = (target_pid.lower_bound, target_pid.upper_bound)
    else:
        relaxed_interval = (ignorance_pid.lower_bound, ignorance_pid.upper_bound)

    combined_interval, inconsistent_components = _intersect_or_envelope(
        relaxed_interval, target_pid
    )
    lower, upper = combined_interval

    assumptions_used = [
        "selection_diagram_constraints",
        "transport_selection_relaxation",
        f"resolved_s_nodes={resolved}/{total_s}" if total_s else "resolved_s_nodes=0/0",
    ]
    if source_pid is not None:
        assumptions_used.append("source_partial_identification")
    if target_pid is not None:
        assumptions_used.append("target_partial_identification")
    if unresolved:
        assumptions_used.append("unresolved_selection_bias")
    if inconsistent_components:
        assumptions_used.append("non_nested_component_bounds")

    component_results = [result for result in (source_pid, target_pid) if result is not None]
    if informative_weight < 1.0 or not component_results:
        component_results.append(ignorance_pid)
    all_sharp = bool(component_results) and all(
        result.bounds_type == "sharp_lp" for result in component_results
    )
    exact_transport = unresolved == 0 and all_sharp and not inconsistent_components

    relaxation_gap_candidates = [
        result.relaxation_gap for result in component_results if result.relaxation_gap is not None
    ]
    ignorance_width = ignorance_pid.bound_width
    final_width = upper - lower
    if exact_transport:
        relaxation_gap = 0.0
    else:
        relaxation_gap = float(
            max([0.0, ignorance_width - final_width, *relaxation_gap_candidates])
        )

    min_conf = min((result.confidence for result in component_results), default=0.05)
    if exact_transport:
        confidence = min(0.95, max(0.75, min_conf))
    elif unresolved == 0:
        confidence = max(0.35, min(0.8, min_conf))
    else:
        confidence = max(0.15, min(0.65, min_conf * max(informative_weight, 0.5)))

    return PartialIdentificationResult(
        method=BoundMethod.TRANSPORT_BOUNDS,
        lower_bound=lower,
        upper_bound=upper,
        confidence=float(confidence),
        assumptions_used=assumptions_used,
        display_label="Selection-aware transport bounds",
        bounds_type="sharp_lp" if exact_transport else "relaxed_polynomial",
        relaxation_gap=relaxation_gap,
        discretization_method=_combine_methods(source_pid, target_pid, ignorance_pid),
        n_bins_final=max(
            (result.n_bins_final or 0 for result in component_results),
            default=None,
        )
        or None,
        discretization_converged=(
            None
            if not component_results
            else all(result.discretization_converged is not False for result in component_results)
        ),
        n_refinement_steps=sum(result.n_refinement_steps for result in component_results),
    )


__all__ = ["transport_bounds"]
