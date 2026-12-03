"""Compare a finite joint shock law on exact, executed Foundry/N5 policy arms."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from fractions import Fraction
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts import (
    ArtifactRef,
    PutOptions,
    SchemaInfo,
    artifact_ref_identity_key,
    ensure_ir_artifact_store,
    input_ref_from_artifact_ref,
    load_core_json_artifact,
)
from polisyos.core.canon import CanonSpec
from polisyos.ir import NCMSpecRef, load_ncm_spec_default_view
from polisyos.runtime.quality.n5_modelwise_program_comparison import (
    ModelwiseProgramComparison,
    read_modelwise_program,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore, InputRef
    from polisyos.runtime.quality.n5_modelwise_program_comparison import (
        ModelwiseComparisonRead,
        ModelwiseContrast,
    )

_KIND = "runtime.quality.correlated_policy_stress"
_SCHEMA = SchemaInfo(name="polisyos.runtime.CorrelatedPolicyStress", version="1.0")
_CANON = CanonSpec(forbid_floats=False, forbid_nan_inf=True)
_Name = Annotated[str, Field(pattern=r"\S", max_length=256)]
_FiniteDecimal = Annotated[Decimal, Field(allow_inf_nan=False)]
_Probability = Annotated[Decimal, Field(ge=0, le=1, allow_inf_nan=False)]
_Money = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
_Arm = Literal["enacted", "alternative"]
_Cell = Literal["neither", "first_only", "second_only", "together"]
_ARMS: tuple[_Arm, ...] = ("enacted", "alternative")
_CELLS: dict[tuple[bool, bool], _Cell] = {
    (False, False): "neither",
    (True, False): "first_only",
    (False, True): "second_only",
    (True, True): "together",
}
_SIZE = {cell: sum(bits) for bits, cell in _CELLS.items()}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class BinaryShockLaw(_Model):
    """Declared probability mass over all four exact binary shock configurations."""

    neither: _Probability
    first_only: _Probability
    second_only: _Probability
    together: _Probability

    def mass(self, cell: _Cell) -> Decimal:
        """Return the declared probability of a fully specified configuration."""
        return getattr(self, cell)

    @model_validator(mode="after")
    def _check_probability_mass(self) -> BinaryShockLaw:
        if sum(Fraction(self.mass(cell)) for cell in _CELLS.values()) != 1:
            raise ValueError("correlated_stress_probability_mass_not_one")
        return self


class CorrelatedStressGroup(_Model):
    """One verified native comparison and a proposed risk rule for its exact cohort."""

    population_scope: _Name
    comparison_ref: ArtifactRef
    minimum_outcome: _FiniteDecimal
    shock_law: BinaryShockLaw


class CorrelatedPolicyStressRequest(_Model):
    """Select the compiled measures, groups, decision budget and scoped joint stress."""

    case_id: _Name
    risk_owner: _Name
    risk_rule_version: _Name
    horizon_start: date
    horizon_end: date
    knowledge_cutoff: AwareDatetime
    outcome: _Name
    unit: _Name
    objective_population: _Name
    shock_variables: tuple[_Name, _Name]
    groups: tuple[CorrelatedStressGroup, ...] = Field(min_length=1, max_length=8)
    switch_cost: _Money
    switch_budget: _Money
    cost_unit: _Name

    @model_validator(mode="after")
    def _check_case_scope(self) -> CorrelatedPolicyStressRequest:
        groups = {row.population_scope for row in self.groups}
        refs = {artifact_ref_identity_key(row.comparison_ref) for row in self.groups}
        if (
            len(groups) != len(self.groups)
            or len(refs) != len(self.groups)
            or self.objective_population not in groups
        ):
            raise ValueError("correlated_stress_population_denominator_mismatch")
        if (
            self.horizon_start >= self.horizon_end
            or self.knowledge_cutoff.astimezone(UTC).date() > self.horizon_start
        ):
            raise ValueError("correlated_stress_invalid_forecast_horizon")
        if len(set(self.shock_variables)) != 2 or self.outcome in self.shock_variables:
            raise ValueError("correlated_stress_shocks_must_be_distinct_covariates")
        return self


class StressCellOutcome(_Model):
    """Native outcome of one executed arm, with its margin and scenario probability."""

    case: _Cell
    active_shocks: tuple[str, ...]
    probability: Decimal
    outcome: Decimal
    floor_margin: Decimal


class GroupStressOutcome(_Model):
    """Within-model outcomes, sample-free tail mass, and the non-compensable floor."""

    population_scope: str
    arm: _Arm
    thresholds_are_scenario_assumptions: Literal[True] = True
    minimum_outcome: Decimal
    weighted_mean: Decimal
    worst_margin: Decimal
    breach_probability: Decimal
    minimal_breaches: tuple[_Cell, ...]
    cells: tuple[StressCellOutcome, ...]


class StructuralStressBranch(_Model):
    """One fully executed SCM family, with rankings and protection kept separate."""

    model_ref: ArtifactRef
    group_results: tuple[GroupStressOutcome, ...]
    expected_improvement: Decimal
    feasible_arms: tuple[_Arm, ...]
    preferred_arms: tuple[_Arm, ...]


class StressProbe(_Model):
    """A group-specific observation whose result can discriminate model predictions."""

    population_scope: str
    active_shocks: tuple[str, ...]
    predicted_effects: tuple[Decimal, ...]


class CorrelatedPolicyStressComparison(_Model):
    """Scoped candidate assessment with dispersion and structural uncertainty separated."""

    schema_version: Literal["policyos.correlated_policy_stress.v1"] = (
        "policyos.correlated_policy_stress.v1"
    )
    authority_purpose: Literal["finite_candidate_scenario_comparison"] = (
        "finite_candidate_scenario_comparison"
    )
    may_not_use_for: tuple[str, ...] = (
        "empirical_causal_effect",
        "validated_real_world_risk",
        "deployment_authority",
        "publication_authority",
    )
    temporal_semantics: Literal["one_static_step_on_selected_calendar_window"] = (
        "one_static_step_on_selected_calendar_window"
    )
    risk_basis_status: Literal["declared_local_scenario"] = "declared_local_scenario"
    request: CorrelatedPolicyStressRequest
    compile_report_ref: ArtifactRef
    region: str
    enacted_ids: tuple[str, ...]
    alternative_ids: tuple[str, ...]
    branches: tuple[StructuralStressBranch, ...]
    structural_improvement_range: tuple[Decimal, Decimal]
    robust_arms: tuple[_Arm, ...]
    common_preferred_arms: tuple[_Arm, ...]
    additional_switch_budget: Decimal
    next_step: Literal[
        "retain_enacted", "shadow_compare", "observe_before_selection", "redesign_and_reassess"
    ]
    distinguishing_observation: StressProbe | None = None


class CorrelatedPolicyStressRead(CorrelatedPolicyStressComparison):
    """Cold read of the recomputed result, with its exact selected report reference."""

    result_ref: ArtifactRef


def _inputs(request: CorrelatedPolicyStressRequest) -> list[InputRef]:
    return [
        input_ref_from_artifact_ref(row.comparison_ref, role=f"n5_group:{index}")
        for index, row in enumerate(request.groups)
    ]


def _scope(
    request: CorrelatedPolicyStressRequest,
    group: CorrelatedStressGroup,
    native: ModelwiseComparisonRead,
) -> None:
    if native.population_scope != group.population_scope:
        raise ValueError("correlated_stress_population_scope_mismatch")
    if (native.outcome, native.outcome_unit) != (request.outcome, request.unit):
        raise ValueError("correlated_stress_outcome_scope_mismatch")
    requested_window = f"{request.horizon_start.isoformat()}/{request.horizon_end.isoformat()}"
    if (
        native.valid_time_scope != requested_window
        or datetime.fromisoformat(native.tx_time_scope) != request.knowledge_cutoff
        or native.horizon != "one_static_step"
    ):
        raise ValueError("correlated_stress_native_horizon_mismatch")
    if set(request.shock_variables) & set(native.variable_map.values()):
        raise ValueError("correlated_stress_shock_is_a_policy_target")


def _cell_rows(
    request: CorrelatedPolicyStressRequest, source: ModelwiseProgramComparison
) -> dict[_Cell, int]:
    selected: dict[_Cell, int] = {}
    first, second = request.shock_variables
    for index, evidence in enumerate(source.request.evidence_rows):
        left, right = evidence.get(first), evidence.get(second)
        if left not in (0, 1) or right not in (0, 1):
            raise ValueError("correlated_stress_native_binary_support_missing")
        cell = _CELLS[(bool(left), bool(right))]
        if cell in selected:
            raise ValueError("correlated_stress_native_support_duplicate")
        selected[cell] = index
    if set(selected) != set(_CELLS.values()):
        raise ValueError("correlated_stress_native_binary_support_missing")
    return selected


def _require_pre_treatment_shocks(
    store: ArtifactStore, native: ModelwiseComparisonRead, shock_variables: tuple[str, str]
) -> None:
    # The same mixture is applied to both arms only for variables outside their
    # causal influence. This finite profile qualifies roots from the actual SCM.
    ir = ensure_ir_artifact_store(store)
    for contrast in native.contrasts:
        ref = NCMSpecRef.model_validate(contrast.model_ref.model_dump(mode="python"))
        model = load_ncm_spec_default_view(ir, ref)
        if model.scm_spec is None:
            roots = {
                equation.variable for equation in model.structural_equations if not equation.parents
            }
        else:
            graph = model.scm_spec.graph
            roots = set(graph.nodes) - {edge.dst for edge in graph.edges}
        if not set(shock_variables) <= roots:
            raise ValueError("correlated_stress_shock_scope_not_pre_treatment")


def _comparison_basis(native: ModelwiseComparisonRead) -> tuple[object, ...]:
    return (
        artifact_ref_identity_key(native.compile_report_ref),
        tuple(artifact_ref_identity_key(model.model_ref) for model in native.contrasts),
        native.region,
        native.enacted_ids,
        native.alternative_ids,
        native.variable_map,
        native.seed,
        native.replications,
    )


def _group_result(
    request: CorrelatedPolicyStressRequest,
    group: CorrelatedStressGroup,
    contrast: ModelwiseContrast,
    rows: dict[_Cell, int],
    arm: _Arm,
) -> GroupStressOutcome:
    cells = []
    for states, cell in _CELLS.items():
        stratum = contrast.strata[rows[cell]]
        outcome = Decimal(str(stratum.enacted if arm == "enacted" else stratum.alternative))
        cells.append(
            StressCellOutcome(
                case=cell,
                active_shocks=tuple(
                    name
                    for name, active in zip(request.shock_variables, states, strict=True)
                    if active
                ),
                probability=group.shock_law.mass(cell),
                outcome=outcome,
                floor_margin=outcome - group.minimum_outcome,
            )
        )
    breaches = tuple(cell for cell in cells if cell.floor_margin < 0)
    smallest_breach = min((_SIZE[cell.case] for cell in breaches), default=None)
    zero = Decimal(0)
    return GroupStressOutcome(
        population_scope=group.population_scope,
        arm=arm,
        minimum_outcome=group.minimum_outcome,
        weighted_mean=sum((cell.outcome * cell.probability for cell in cells), zero),
        worst_margin=min(cell.floor_margin for cell in cells),
        breach_probability=sum((cell.probability for cell in breaches), zero),
        minimal_breaches=tuple(
            cell.case for cell in breaches if _SIZE[cell.case] == smallest_breach
        ),
        cells=tuple(cells),
    )


def _branch(
    request: CorrelatedPolicyStressRequest,
    model_ref: ArtifactRef,
    results: tuple[GroupStressOutcome, ...],
) -> StructuralStressBranch:
    feasible = tuple(
        arm
        for arm in _ARMS
        if (arm == "enacted" or request.switch_cost <= request.switch_budget)
        and all(row.worst_margin >= 0 for row in results if row.arm == arm)
    )
    means = {
        row.arm: row.weighted_mean
        for row in results
        if row.population_scope == request.objective_population
    }
    best = max((means[arm] for arm in feasible), default=None)
    return StructuralStressBranch(
        model_ref=model_ref,
        group_results=results,
        expected_improvement=means["alternative"] - means["enacted"],
        feasible_arms=feasible,
        preferred_arms=tuple(arm for arm in feasible if means[arm] == best),
    )


def _probe(branches: tuple[StructuralStressBranch, ...]) -> StressProbe | None:
    best_spread = Decimal(0)
    probe = None
    primary = branches[0].group_results
    for group_offset in range(0, len(primary), len(_ARMS)):
        for index, cell in enumerate(primary[group_offset].cells):
            effects = tuple(
                branch.group_results[group_offset + 1].cells[index].outcome
                - branch.group_results[group_offset].cells[index].outcome
                for branch in branches
            )
            spread = max(effects) - min(effects)
            if cell.probability > 0 and spread > best_spread:
                best_spread = spread
                probe = StressProbe(
                    population_scope=primary[group_offset].population_scope,
                    active_shocks=cell.active_shocks,
                    predicted_effects=effects,
                )
    return probe


def _compare(
    store: ArtifactStore, request: CorrelatedPolicyStressRequest
) -> CorrelatedPolicyStressComparison:
    loaded = []
    for group in request.groups:
        native = read_modelwise_program(store, group.comparison_ref)
        _scope(request, group, native)
        source = ModelwiseProgramComparison.model_validate(
            load_core_json_artifact(store, group.comparison_ref)
        )
        loaded.append((native, _cell_rows(request, source)))
    first = loaded[0][0]
    comparable = _comparison_basis(first)
    if any(_comparison_basis(result) != comparable for result, _ in loaded[1:]):
        raise ValueError("correlated_stress_comparison_basis_mismatch")
    _require_pre_treatment_shocks(store, first, request.shock_variables)
    branches = tuple(
        _branch(
            request,
            contrast.model_ref,
            tuple(
                _group_result(request, group, result.contrasts[index], rows, arm)
                for group, (result, rows) in zip(request.groups, loaded, strict=True)
                for arm in _ARMS
            ),
        )
        for index, contrast in enumerate(first.contrasts)
    )
    effects = tuple(branch.expected_improvement for branch in branches)
    robust = tuple(arm for arm in _ARMS if all(arm in b.feasible_arms for b in branches))
    common = tuple(arm for arm in robust if all(arm in b.preferred_arms for b in branches))
    probe = None if common else _probe(branches)
    if "enacted" in common or (not common and "enacted" in robust):
        next_step = "retain_enacted"
    elif common:
        next_step = "shadow_compare"
    elif probe is not None:
        next_step = "observe_before_selection"
    else:
        next_step = "redesign_and_reassess"
    return CorrelatedPolicyStressComparison(
        request=request,
        compile_report_ref=first.compile_report_ref,
        region=first.region,
        enacted_ids=first.enacted_ids,
        alternative_ids=first.alternative_ids,
        branches=branches,
        structural_improvement_range=(min(effects), max(effects)),
        robust_arms=robust,
        common_preferred_arms=common,
        additional_switch_budget=max(Decimal(0), request.switch_cost - request.switch_budget),
        next_step=next_step,
        distinguishing_observation=probe,
    )


def execute_correlated_policy_stress(
    store: ArtifactStore, request: CorrelatedPolicyStressRequest
) -> ArtifactRef:
    """Compute and persist joint stress from the complete executed N5 comparisons."""
    request = CorrelatedPolicyStressRequest.model_validate(request)
    comparison = _compare(store, request)
    return store.put_json(
        comparison,
        PutOptions(
            kind=_KIND, media_type="application/json", schema=_SCHEMA, inputs=_inputs(request)
        ),
        canon_spec=_CANON,
        return_selected_profile=True,
    )


def read_correlated_policy_stress(
    store: ArtifactStore, ref: ArtifactRef
) -> CorrelatedPolicyStressRead:
    """Reopen the selected result and refuse stale risk or protection summaries."""
    if ref.kind != _KIND or ref.media_type != "application/json" or not ref.manifest_profile_sha256:
        raise ValueError("correlated_stress_exact_report_required")
    stored = CorrelatedPolicyStressComparison.model_validate(load_core_json_artifact(store, ref))
    manifest = store.get_manifest(ref)
    if (
        not store.verify(ref).ok
        or manifest.artifact_schema != _SCHEMA
        or manifest.inputs != _inputs(stored.request)
    ):
        raise ValueError("correlated_stress_report_lineage_mismatch")
    computed = _compare(store, stored.request)
    if computed != stored:
        raise ValueError("correlated_stress_stale_summary")
    return CorrelatedPolicyStressRead(result_ref=ref, **computed.model_dump())
