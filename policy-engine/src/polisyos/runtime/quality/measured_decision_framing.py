"""Bind measured policy search to the exact selected Runtime framing."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, cast

from polisyos.core.artifacts import ArtifactRef
from polisyos.core.contracts import load_variable_representation
from polisyos.runtime.quality.problem_framing import (
    FRAMING_CONTEXT_KEY,
    FramingPopulation,
    ProblemFramingRepository,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactStore
    from polisyos.ir.governance import ProblemFrame
    from polisyos.scientist.policy_design import MeasuredDecisionSelection


def verify_measured_decision_framing(
    store: ArtifactStore, selection: MeasuredDecisionSelection, frame: ProblemFrame
) -> None:
    """Reopen the selected frame and check the actual outcome, groups and time coordinates.

    Search objectives may add targets and weights. New objective or group coordinates
    require a fresh framing selection. The search rule owner separately checks hard limits.
    """
    source = selection.selected_framing
    if source is None:
        raise ValueError("measured_search_framing_missing")
    problem = ProblemFramingRepository(store).read_selected_problem(
        ArtifactRef.model_validate(source.selection_ref.model_dump()),
        tenant_id=source.tenant_id,
        cell_id=source.cell_id,
        job_id=source.job_id,
        run_id=source.run_id,
    )
    projection = cast("ProblemFrame", problem.to_ir_problem_frame())
    if (
        projection.problem_id != frame.problem_id
        or projection.domain != frame.domain
        or {(item.objective_id, item.metric_id, item.direction) for item in projection.objectives}
        != {(item.objective_id, item.metric_id, item.direction) for item in frame.objectives}
        or {item.stakeholder_id for item in projection.stakeholders}
        != {item.stakeholder_id for item in frame.stakeholders}
        or not set(projection.notes) <= set(frame.notes)
    ):
        raise ValueError("measured_search_framing_scope_changed")

    planning_time = problem.jurisdiction_time.time_semantics
    as_of = datetime.fromisoformat(problem.jurisdiction_time.as_of)
    if (
        planning_time is None
        or planning_time != selection.planning_time
        or as_of.utcoffset() is None
        or as_of != selection.as_of
    ):
        raise ValueError("measured_search_framing_horizon_changed")

    framing = problem.nl_provenance.source_context[FRAMING_CONTEXT_KEY]
    groups = {
        group.population_id: group.population_ref or group.population_id
        for group in map(FramingPopulation.model_validate, framing["target_population"])
    }
    outcome_metric = problem.outcome_of_interest.metric_id
    for metric, ref in selection.measurement_definitions.items():
        representation = load_variable_representation(store, ref)
        group = selection.measurement_groups.get(metric)
        if group is None or groups.get(group) != representation.population_ref:
            raise ValueError("measured_search_framing_population_changed")
        if metric == outcome_metric and representation.revision != framing["measurement_version"]:
            raise ValueError("measured_search_framing_measurement_changed")
    if outcome_metric not in selection.measurement_definitions:
        raise ValueError("measured_search_framing_outcome_missing")
