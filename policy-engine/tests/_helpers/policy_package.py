"""Controlled independent mechanisms for the package's ordinary runtime entry point."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

from polisyos.core.artifacts import FileSystemCAS, load_core_json_artifact
from polisyos.foundry.execute import admit_execution_source
from polisyos.ir.governance import InterventionSpec, ScheduleSpec
from polisyos.ir.trinity import ModelSpec
from polisyos.runtime.quality.candidate_mechanism_registry import (
    execute_candidate_mechanism_registry,
    read_candidate_mechanism_registry,
)
from polisyos.runtime.quality.design_search_portfolio import (
    DesignSearchMetric,
    DesignSearchProgram,
    DesignSearchRequest,
    execute_design_search_portfolio,
    read_design_search_portfolio,
)
from polisyos.runtime.quality.legal_action_applicability import (
    LegalActionTarget,
    execute_legal_action_applicability,
)
from polisyos.runtime.quality.policy_delivery_incidence import (
    DeliveryCapacityBucket,
    PolicyDeliveryCapacity,
    persist_policy_delivery_capacity,
)
from polisyos.runtime.quality.policy_package import PolicyPackageRequest, PolicyPackageTrust
from polisyos.runtime.quality.temporal_policy_baseline import read_temporal_policy_baseline
from polisyos.runtime.quality.world_model_record import (
    load_world_model_record,
    world_model_artifact_views,
)
from polisyos.scientist.policy_design import FiniteProgramAxis, FiniteProgramBudget
from tests._helpers.candidate_mechanism_registry import build_candidate_mechanism_case
from tests._helpers.design_search_portfolio import (
    ACCESS,
    BURDEN,
    FLOOR,
    _compile_program,
    _decision,
    _measurement,
    _policy,
)
from tests._helpers.legal_action_applicability import (
    LEGAL_AS_OF,
    LEGAL_KNOWN_AT,
    LEGAL_SCOPE,
    LegalActionFixture,
    build_legal_action_fixture,
)

if TYPE_CHECKING:
    from polisyos.core.artifacts import ArtifactRef
    from polisyos.ir.governance import PolicySpec
    from polisyos.scientist.policy_design import CurrentPolicyTrust

MAJORITY = ("a", "b", "c")
ORDERS = ("latent_forward", "latent_reverse")
_PACKAGE_LEGAL_SCOPE = LEGAL_SCOPE.model_copy(update={"population": "resident"})


@dataclass(frozen=True)
class PackageCase:
    """Reusable requests in one controlled portfolio, with signed scoped legal inputs."""

    root: Path
    store: FileSystemCAS
    requests: dict[str, PolicyPackageRequest]
    trust: PolicyPackageTrust
    legal: LegalActionFixture


def _action(
    name: str,
    priority: int,
    target: dict[str, object],
    rate: str,
    *,
    prerequisites: tuple[str, ...] = (),
) -> InterventionSpec:
    return InterventionSpec.model_validate(
        {
            "intervention_id": name,
            "kind": "tax_subsidy",
            "target": target,
            "target_population_type": "resident",
            "target_region_ids": ["north"],
            "schedule": ScheduleSpec(start_step=0, duration_steps=1),
            "priority": priority,
            "params": {"rate": Decimal(rate), "target_world_slot": "agents.income"},
            "lex_provision_ref": "notice_rule",
            "execution_prerequisites": list(prerequisites),
        }
    )


def _policies() -> tuple[PolicySpec, ...]:
    disjoint = tuple(
        _action(
            name,
            ordinal,
            {
                "kind": "predicate",
                "field": "id",
                "operator": "in",
                "value": list(range(40 * ordinal + 1, 40 * (ordinal + 1) + 1)),
            },
            ".5",
        )
        for ordinal, name in enumerate(MAJORITY)
    )
    same = {"kind": "predicate", "field": "id", "operator": "==", "value": 1}
    dynamic = {
        "kind": "all_of",
        "clauses": [
            same,
            {
                "kind": "predicate",
                "field": "income",
                "operator": ">=",
                "value": Decimal("10.125"),
            },
        ],
    }
    a, b, c = disjoint
    return (
        _policy("capacity_clash", *disjoint),
        _policy(
            "capacity_dependency", a, b.model_copy(update={"execution_prerequisites": ["a"]}), c
        ),
        _policy(
            ORDERS[0],
            _action("a", 0, same, ".125"),
            _action("b", 1, same, ".125"),
            _action("c", 2, dynamic, ".125"),
        ),
        _policy(
            ORDERS[1],
            _action("a", 1, same, ".125"),
            _action("b", 2, same, ".125"),
            _action("c", 0, dynamic, ".125"),
        ),
    )


def _programs(
    root: Path,
) -> tuple[FileSystemCAS, ArtifactRef, CurrentPolicyTrust, dict[str, str], str]:
    case = build_candidate_mechanism_case(
        root,
        incomes=(10.5, *((8.0,) * 120)),
        opening_balance=1000.0,
        additional_objectives=(
            {
                "objective_id": "burden",
                "description": "Prefer fewer upper-bracket crossings in the protected group.",
                "metric_id": BURDEN,
                "direction": "minimize",
            },
        ),
    )
    store = case.store
    baseline = read_temporal_policy_baseline(store, case.request.baseline_ref, trust=case.trust)
    world_ref = baseline.request.world_ref
    world = load_world_model_record(store, world_ref)
    views = world_model_artifact_views(world)
    model = ModelSpec.model_validate(load_core_json_artifact(store, views.model_spec_ref))
    registry_ref = asyncio.run(
        execute_candidate_mechanism_registry(
            store,
            case.request.model_copy(
                update={"grammar_refs": tuple(map(case.persist_grammar, _policies()))}
            ),
            trust=case.trust,
        )
    )
    registry = read_candidate_mechanism_registry(store, registry_ref, trust=case.trust)
    ids = {item.policy.policy_id: item.candidate_id for item in registry.candidates}
    assert set(ids) == {policy.policy_id for policy in _policies()}, registry.excluded
    definitions = {
        metric: _measurement(store, metric, baseline.measurement_version)
        for metric in (ACCESS, BURDEN, FLOOR)
    }
    decision = _decision(case, definitions, scenario_worlds=(world_ref,))
    binding = world.slot_binding("agents.income")
    assert binding is not None
    metrics = tuple(
        DesignSearchMetric(
            metric_id=metric,
            definition_ref=definitions[metric],
            slot_id="agents.income",
            slot_unit=binding.unit,
            population_ref="resident",
            population_positions=positions,
            threshold=threshold,
        )
        for metric, positions, threshold in (
            (ACCESS, (), 10.8),
            (BURDEN, (0,), 10.8),
            (FLOOR, (0,), 9.6),
        )
    )
    request = DesignSearchRequest(
        registry_ref=registry_ref,
        world_ref=world_ref,
        decision_ref=decision,
        model_worlds={"controlled": world_ref},
        axes=(
            FiniteProgramAxis(metric_id=ACCESS, unit="ratio", direction="maximize"),
            FiniteProgramAxis(metric_id=BURDEN, unit="ratio", direction="minimize"),
        ),
        metrics=metrics,
        programs=tuple(
            DesignSearchProgram(
                candidate_id=item.candidate_id,
                compile_reports={"controlled": _compile_program(case, item.policy, views, model)},
            )
            for item in registry.candidates
        ),
        budget=FiniteProgramBudget(
            joint_trials=len(ids),
            work_units=len(ids),
            protected_trials=1,
        ),
    )
    search = execute_design_search_portfolio(store, request, trust=case.trust)
    return store, search, case.trust, ids, case.problem.design_problem_id


def build_policy_package_case(root: Path) -> PackageCase:
    """Execute real L07 search, then bind its exact policies to local L08 inputs."""
    root.mkdir(parents=True, exist_ok=True)
    store, search_ref, search_trust, ids, case_id = _programs(root)
    return bind_policy_package_case(root, store, search_ref, search_trust, ids, case_id)


def bind_policy_package_case(
    root: Path,
    store: FileSystemCAS,
    search_ref: ArtifactRef,
    search_trust: CurrentPolicyTrust,
    ids: dict[str, str],
    case_id: str,
) -> PackageCase:
    """Pin independent legal and capacity inputs over a previously selected native search."""
    search = read_design_search_portfolio(store, search_ref, trust=search_trust)
    targets = {}
    for name, candidate in ids.items():
        native = admit_execution_source(store, search.native_result_refs[candidate]["controlled"])
        assert native.basis is not None
        targets[name] = tuple(
            LegalActionTarget(
                step_id=measure,
                policy_ref=native.basis.trinity_bundle_ref,
                requirement_id="notice_rule",
                scope=_PACKAGE_LEGAL_SCOPE,
            )
            for measure in MAJORITY
        )
    legal = build_legal_action_fixture(
        store,
        tmp_path=root / "lex",
        targets=tuple(row for rows in targets.values() for row in rows),
    )
    capacity_ref = persist_policy_delivery_capacity(
        store,
        PolicyDeliveryCapacity(
            case_id=case_id,
            district="north",
            revision="l08-slot-capacity-r1",
            buckets=(
                DeliveryCapacityBucket(
                    start_on=date(2026, 7, 1),
                    until_on=date(2026, 8, 1),
                    channel="counter",
                    slots=110,
                    incumbent_slots=10,
                ),
            ),
        ),
    )
    trust = PolicyPackageTrust(search_trust=search_trust, legal_trust=legal.trust)
    requests = {}
    for name, rows in targets.items():
        refs = {
            target.step_id: execute_legal_action_applicability(
                store,
                legal.request.model_copy(update={"targets": (target,)}),
                trust=trust.legal_trust,
            )
            for target in rows
        }
        requests[name] = PolicyPackageRequest(
            search_ref=search_ref,
            candidate_id=ids[name],
            model_id="controlled",
            legal_refs=refs,
            legal_scope=_PACKAGE_LEGAL_SCOPE,
            capacity_ref=capacity_ref,
            channel="counter",
            resource_metric_id=ACCESS,
            as_of=LEGAL_AS_OF,
            known_at=LEGAL_KNOWN_AT,
            removed_measures={
                "capacity_clash": ("c",),
                "capacity_dependency": ("a",),
                ORDERS[0]: (),
                ORDERS[1]: (),
            }[name],
        )
    return PackageCase(root, store, requests, trust, legal)
