"""Prepare the local N4 search case on the native temporal baseline."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import cycle, islice
from typing import TYPE_CHECKING, Literal

from polisyos.core.artifacts import (
    ArtifactRef,
    FileSystemCAS,
    ensure_ir_artifact_store,
    load_core_json_artifact,
)
from polisyos.ir.governance import InterventionSpec, PolicySpec, ProblemFrame
from polisyos.ir.trinity import ModelSpec, TrinityBundle, persist_trinity_bundle_artifact
from polisyos.runtime.quality.candidate_mechanism_registry import CandidateMechanismRegistryRequest
from polisyos.runtime.quality.problem_framing import (
    ProblemFramingRepository,
    ProblemFramingSelectionRequest,
    ProblemFramingSubmission,
    problem_framing_selection_ref,
)
from polisyos.runtime.quality.temporal_policy_baseline import TemporalPolicyBaselineRead
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.policy_design import CurrentPolicyTrust

if TYPE_CHECKING:
    from pathlib import Path

    from polisyos.runtime.quality.design_problem import DesignProblem

_CASE = "district_access"
_METRIC = "eligible_reach_share"
_QUESTION = "How can the district reach more eligible residents at the counter?"
_SCOPE = {
    "tenant_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
    "cell_id": "cell-a",
    "actor_subject": "operator-district-access",
}


@dataclass(frozen=True)
class CandidateMechanismCase:
    """Exact inputs for generation and downstream compile/search verification."""

    store: FileSystemCAS
    request: CandidateMechanismRegistryRequest
    trust: CurrentPolicyTrust
    problem: DesignProblem
    frame: ProblemFrame
    model: ModelSpec

    def persist_grammar(self, policy: PolicySpec) -> ArtifactRef:
        """Persist an exact native Trinity program under the case's frame and world."""
        bundle = TrinityBundle(
            problem_frame=self.frame,
            policy_spec=policy,
            model_spec=self.model,
        )
        ref = persist_trinity_bundle_artifact(ensure_ir_artifact_store(self.store), bundle)
        return ArtifactRef.model_validate(ref.model_dump())


def district_funding_action(
    identifier: str,
    *,
    operator: str = "tax_subsidy",
    slot: str = "agents.income",
    rate: str = ".25",
    target: str | int = 0,
    priority: int | None = None,
) -> InterventionSpec:
    """Declare one typed funding lever with a stable direct effect and recipient."""
    return InterventionSpec.model_validate(
        {
            "intervention_id": identifier,
            "kind": operator,
            "target": {"kind": "predicate", "field": "id", "operator": "==", "value": target},
            "target_region_ids": ["north"],
            "target_population_type": "resident",
            "schedule": {"start_step": 0, "duration_steps": 1},
            "priority": priority,
            "params": {"rate": Decimal(rate), "target_world_slot": slot},
        }
    )


def district_funding_policy(identifier: str, *actions: InterventionSpec) -> PolicySpec:
    """Keep display naming separate from the executable outcome coordinates."""
    return PolicySpec.model_validate(
        {
            "policy_id": identifier,
            "name": {"en": "Reach eligible residents", "ua": "Охопити мешканців, які мають право"},
            "interventions": actions,
        }
    )


def _produce_baseline(
    root: Path,
    incomes: tuple[float, ...],
    channel: Literal["counter", "online"],
    opening_balance: float = 8.0,
    *,
    store: FileSystemCAS | None = None,
) -> tuple[FileSystemCAS, ArtifactRef, CurrentPolicyTrust]:
    import pytest

    from polisyos.runtime.quality.temporal_policy_baseline import (
        TemporalPolicyBaselineRequest,
        execute_temporal_policy_baseline,
    )
    from polisyos.scientist.policy_design import (
        PolicyDeliveryJournal,
        compare_current_policy,
        load_policy_input,
    )
    from polisyos.scientist.policy_design.current_policy_inputs import persist_current_policy_input
    from tests._helpers import world_model_record as wm
    from tests._helpers.current_policy import persist_district_access_fixture
    from tests.integration.runtime_quality.test_temporal_policy_baseline import (
        _EARLY_AT,
        _JANUARY_28,
        _compile_world,
        _followup_report,
        _write_world,
    )
    from tests.integration.runtime_quality.test_temporal_policy_baseline import (
        _SCOPE as _TEMPORAL_SCOPE,
    )

    if store is None:
        store = FileSystemCAS(root / "cas")
    fixture = persist_district_access_fixture(store)
    rules = fixture.rules
    reconstruction = compare_current_policy(store, fixture.request, trust=rules.trust)
    report = _followup_report(store, fixture, late=False)
    if channel == "online":
        source = load_policy_input(store, PolicyDeliveryJournal, report)
        records = []
        for row in source.records:
            if row.case_id.startswith("north-resident-online-"):
                ordinal = int(row.case_id.removeprefix("north-resident-online-"))
                if ordinal >= 104:
                    row = row.model_copy(update={"admitted_on": None, "completed_on": None})
                if ordinal >= 128:
                    row = row.model_copy(update={"registered_on": None})
            records.append(row)
        # The online profile has its own observed cohort and a terminating
        # 104/128 practice rate, which the selected compiled plan represents.
        report = persist_current_policy_input(
            store, source.model_copy(update={"revision": "online-jan26", "records": tuple(records)})
        )
    snapshot = (
        "district-january-online-design-basis"
        if channel == "online"
        else "district-january-design-basis"
    )
    _write_world(
        root,
        snapshot,
        _EARLY_AT,
        (
            fixture.request.population_ref,
            fixture.request.measurement_ref,
            fixture.request.journal_ref,
            report,
        ),
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            wm,
            "FABRIC_PAYLOAD",
            {
                **wm.FABRIC_PAYLOAD,
                "agents": {
                    **{
                        key: list(islice(cycle(value), len(incomes)))
                        for key, value in wm.FABRIC_PAYLOAD["agents"].items()
                    },
                    "income": list(incomes),
                },
                "government_balance": opening_balance,
            },
        )
        world = _compile_world(root, store, snapshot, _EARLY_AT)
    ref = execute_temporal_policy_baseline(
        store,
        TemporalPolicyBaselineRequest(
            catalog_ref=rules.catalog_ref,
            reconstruction_ref=reconstruction,
            world_ref=world.record_ref,
            exec_plan_ref=world.exec_plan_ref,
            scope=_TEMPORAL_SCOPE.model_copy(update={"channel": channel}),
            known_at=_JANUARY_28,
            state_on=date(2026, 1, 28),
            start_on=date(2026, 1, 31),
            until_on=date(2026, 2, 3),
            continued_practice_id="practice",
            draft_rule_ref=rules.draft,
            seed=23,
        ),
        trust=rules.trust,
    )
    return store, ref, rules.trust


def build_candidate_mechanism_case(
    root: Path,
    *,
    retained_baseline: Path | None = None,
    store: FileSystemCAS | None = None,
    incomes: tuple[float, ...] = (2.0,),
    opening_balance: float = 8.0,
    additional_objectives: tuple[dict[str, object], ...] = (),
    channel: Literal["counter", "online"] | None = None,
    operator_kinds: tuple[str, ...] = ("tax_subsidy", "income_tax"),
    unresolved_population_unknown: bool = False,
) -> CandidateMechanismCase:
    """Frame an exact synthetic roster, or retain the original unanswered fact."""
    from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline
    from polisyos.scientist.policy_design import load_policy_input
    from polisyos.scientist.policy_design.current_policy_inputs import PolicyPopulation

    root.mkdir(parents=True, exist_ok=True)
    if retained_baseline is not None and store is not None:
        raise ValueError("retained baseline supplies its own candidate store")
    if retained_baseline is None:
        if not incomes:
            raise ValueError("local candidate case fixture requires model rows")
        store, baseline_ref, trust = _produce_baseline(
            root, incomes, channel or "counter", opening_balance, store=store
        )
    else:
        store = FileSystemCAS(retained_baseline / "cas")
        baseline_ref = TemporalPolicyBaselineRead.model_validate_json(
            (retained_baseline / "current.json").read_bytes()
        ).comparison_ref
        trust = CurrentPolicyTrust.model_validate_json(
            (retained_baseline / "local-trust.json").read_bytes()
        )
    baseline = read_temporal_policy_baseline(store, baseline_ref, trust=trust)
    if channel is not None and channel != baseline.request.scope.channel:
        raise ValueError("retained case does not contain the requested delivery channel")
    selected_population_ref: str | None = None
    if not unresolved_population_unknown:
        population = load_policy_input(store, PolicyPopulation, baseline.population_ref)
        scoped_population = tuple(
            case
            for case in population.cases
            if (
                case.scope.district == baseline.request.scope.district
                and case.scope.group == baseline.request.scope.group
                and case.scope.channel == baseline.request.scope.channel
            )
        )
        if (
            population.case_id != baseline.case_id
            or not scoped_population
            or not store.verify(baseline.population_ref).ok
        ):
            raise ValueError("candidate_fixture_selected_population_basis_mismatch")
        selected_population_ref = (
            f"cas://{baseline.population_ref.artifact_id}"
            f"?manifest_profile_sha256={baseline.population_ref.manifest_profile_sha256}"
            f"&district={baseline.request.scope.district}"
            f"&group={baseline.request.scope.group}"
            f"&channel={baseline.request.scope.channel}"
        )
    question = (
        _QUESTION
        if baseline.request.scope.channel == "counter"
        else f"How can the district reach more eligible residents via {baseline.request.scope.channel}?"
    )
    world = load_world_model_record(store, baseline.request.world_ref)
    model = ModelSpec.model_validate(
        load_core_json_artifact(store, world_model_artifact_views(world).model_spec_ref)
    )

    def frame(identifier: str, metric: str) -> dict[str, object]:
        return {
            "frame_id": identifier,
            "source_excerpt": question,
            "problem_statement": "Improve candidate district access via selected fiscal levers.",
            "domain": "fiscal",
            "objectives": [
                {
                    "objective_id": "completion",
                    "description": "Maximize access for the eligible district cohort.",
                    "metric_id": metric,
                },
                *(additional_objectives if identifier == _CASE else ()),
            ],
            "target_population": [
                {
                    "population_id": "resident",
                    # Keep the population identity aligned with measured definitions; the exact
                    # synthetic roster CAS ref is bound through the selected temporal baseline.
                    "population_ref": "resident",
                    "name": (
                        f"Synthetic residents in the retained {baseline.request.scope.district} "
                        f"{baseline.request.scope.channel} cohort"
                        if not unresolved_population_unknown
                        else f"Residents in the northern {baseline.request.scope.channel} channel"
                    ),
                    "eligibility": (
                        f"Cases in {selected_population_ref} matching the exact district, group, "
                        "and channel slice."
                        if not unresolved_population_unknown
                        else "Residents in the retained district access register."
                    ),
                }
            ],
            "jurisdiction_time": {
                "region": baseline.request.scope.district,
                "valid_time": "2026-02",
                "as_of": datetime(2026, 2, 5, 12, tzinfo=UTC).isoformat(),
                "policy_time": "2026-02",
                "data_time": baseline.request.known_at.date().isoformat(),
                "time_semantics": {
                    "frequency": "M",
                    "start_date": "2026-02-06",
                    "end_date": "2026-03-01",
                },
            },
            "outcome": {
                "target_variable": "income",
                "metric_id": metric,
                "estimand": "Candidate change in access for eligible residents.",
            },
            "measurement_version": baseline.measurement_version,
            "candidate_lever_space": {
                "allowed_operator_kinds": list(operator_kinds),
                "candidate_levers": [
                    {
                        "lever_id": f"{kind}_{number}",
                        "operator_kind": kind,
                        "instrument": kind.replace("_", " "),
                        "target_slot": target,
                    }
                    for kind in operator_kinds
                    for number, target in enumerate(("agents.income", "government.balance"))
                ],
            },
            "evidence_needs": [
                {
                    "need_id": "coverage_register",
                    "question": "Which cases are eligible in the current register?",
                    "required_for": metric,
                }
            ],
            "unknowns": (
                [
                    {
                        "unknown_id": "residents_missing",
                        "question": "Which eligible residents are not in the register?",
                        "next_work": "Compare the roster to the reported completions.",
                    }
                ]
                if unresolved_population_unknown
                else []
            ),
        }

    repository = ProblemFramingRepository(store)
    revision = repository.submit(
        ProblemFramingSubmission.model_validate(
            {
                "question": question,
                "language": "en",
                "frames": [frame(_CASE, _METRIC), frame("district_queue", "waiting_days")],
            }
        ),
        **_SCOPE,
    )
    scope = {key: value for key, value in _SCOPE.items() if key != "actor_subject"}
    suffix = (
        "" if baseline.request.scope.channel == "counter" else f"-{baseline.request.scope.channel}"
    )
    scope.update(
        job_id=f"job-l07-district-search{suffix}", run_id=f"run-l07-district-search{suffix}"
    )
    problem = repository.resolve_for_n4(
        ProblemFramingSelectionRequest(
            revision_ref=revision.revision_ref,
            frame_id=_CASE,
            frame_scope_ref=revision.frame_scope_refs[_CASE],
        ),
        question=question,
        actor_subject=_SCOPE["actor_subject"],
        **scope,
    )
    selection_ref = problem_framing_selection_ref(problem)
    assert selection_ref is not None
    ir_frame = ProblemFrame.model_validate(problem.to_ir_problem_frame())
    bundle = TrinityBundle(
        problem_frame=ir_frame,
        policy_spec=district_funding_policy("funding_current", district_funding_action("funding")),
        model_spec=model,
    )
    initial_ref = ArtifactRef.model_validate(
        persist_trinity_bundle_artifact(ensure_ir_artifact_store(store), bundle).model_dump()
    )
    request = CandidateMechanismRegistryRequest(
        selection_ref=selection_ref, baseline_ref=baseline_ref, grammar_refs=(initial_ref,), **scope
    )
    return CandidateMechanismCase(store, request, trust, problem, ir_frame, model)
