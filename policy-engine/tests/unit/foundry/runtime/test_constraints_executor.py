from __future__ import annotations

from decimal import Decimal

import jax.numpy as jnp
import pytest

from polisyos.core.artifacts.manifest import SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import from_canonical_bytes
from polisyos.core.contracts.foundry import (
    CompileRequest,
    CompositeConstraint,
    ExecPlan,
    LoweredConstraint,
    LoweredIR,
    LoweredIRRef,
    ProgramEdge,
    ProgramGraph,
    ProgramGraphRef,
    ProgramNode,
    ProgramOp,
)
from polisyos.core.registry import build_registry_bundle, load_registry_bundle_content
from polisyos.foundry.compile.api import compile as compile_foundry
from polisyos.foundry.contracts.state import GlobalState
from polisyos.foundry.execute.executor import (
    ExecuteArtifacts,
    ExecutionStrictness,
    apply_state_delta,
    execute_program_graph,
)
from polisyos.foundry.methods.exceptions import MethodExecutionAbortError
from polisyos.ir.governance.policy_spec import PolicySpec
from polisyos.ir.governance.problem_frame import ConstraintSpec as ProblemConstraintSpec
from polisyos.ir.governance.problem_frame import ConstraintType, ProblemDomain, ProblemFrame
from polisyos.ir.kernel import (
    DEFAULT_MECHANISM_REGISTRY,
    DEFAULT_MERGE_RULE_REGISTRY,
    DEFAULT_METRIC_REGISTRY,
    DEFAULT_SELECTOR_FIELD_REGISTRY,
    DEFAULT_SLOT_REGISTRY,
    DEFAULT_UNITS_REGISTRY,
)
from polisyos.ir.kernel.constraints import ConstraintRegistry, ConstraintSpec
from polisyos.ir.model_layer.model_spec import ModelSpec
from polisyos.ir.trinity import TrinityBundle

CTX_REF = "sha256:0000000000000000000000000000000000000000000000000000000000000000"


def _registries_with_constraint(store: FileSystemCAS, operator: str):
    constraint_registry = ConstraintRegistry(
        constraints={
            "budget_guard": ConstraintSpec(
                constraint_id="budget_guard",
                slot_id="government.balance",
                operator=operator,
                unit_id="usd",
            )
        }
    )
    bundle = build_registry_bundle(
        store,
        slot_registry=DEFAULT_SLOT_REGISTRY,
        merge_registry=DEFAULT_MERGE_RULE_REGISTRY,
        mechanism_registry=DEFAULT_MECHANISM_REGISTRY,
        constraint_registry=constraint_registry,
        selector_field_registry=DEFAULT_SELECTOR_FIELD_REGISTRY,
        metric_registry=DEFAULT_METRIC_REGISTRY,
        units_registry=DEFAULT_UNITS_REGISTRY,
    )
    return load_registry_bundle_content(store, bundle.bundle_ref), bundle.bundle_ref


@pytest.mark.parametrize(
    ("operator", "state_value", "constraint_value", "should_pass"),
    [
        (">", 5.0, 1.0, True),
        (">", 0.0, 1.0, False),
        ("<", -1.0, 0.0, True),
        ("<", 1.0, 0.0, False),
        ("==", 2.0, 2.0, True),
        ("==", 2.0, 3.0, False),
        ("!=", 2.0, 3.0, True),
        ("!=", 2.0, 2.0, False),
        (">=", 1.0, 1.0, True),
        ("<=", 1.0, 1.0, True),
    ],
)
def test_constraint_operators(
    operator: str, state_value: float, constraint_value: float, should_pass: bool, tmp_path
) -> None:
    store = FileSystemCAS(tmp_path)
    registries, bundle_ref = _registries_with_constraint(store, operator)

    policy_bundle = TrinityBundle(
        problem_frame=ProblemFrame(
            problem_id="problem_1",
            domain=ProblemDomain.FISCAL,
            hard_constraints=[
                ProblemConstraintSpec(
                    constraint_id="budget_guard",
                    constraint_type=ConstraintType.HARD,
                    value=Decimal(str(constraint_value)),
                )
            ],
        ),
        policy_spec=PolicySpec(policy_id="policy_1", interventions=[]),
        model_spec=ModelSpec(
            model_id="model_1",
            data_snapshot_ref=CTX_REF,
            registry_bundle_ref=str(bundle_ref.artifact_id),
        ),
    )

    policy_ref = store.put_json(
        policy_bundle,
        PutOptions(
            kind="ir.trinity_bundle",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.ir.TrinityBundle", version=policy_bundle.schema_version
            ),
        ),
    )
    result = compile_foundry(
        store,
        CompileRequest(
            input_kind="trinity",
            policy_ref=policy_ref,
            registry_bundle_ref=bundle_ref,
        ),
    )
    assert result.ok
    program_ref = next(ref.ref for ref in result.derived_refs if ref.role == "program_graph")
    exec_plan_ref = result.exec_plan_ref
    assert exec_plan_ref is not None

    base_state = GlobalState.empty(n_agents=1, n_firms=1).replace(
        government_balance=jnp.array(state_value, dtype=jnp.float32)
    )

    exec_kwargs = dict(
        store=store,
        program_ref=program_ref,
        exec_plan_ref=exec_plan_ref,
        base_state=base_state,
        mechanism_registry=registries.mechanism_registry,
        slot_registry=registries.slot_registry,
        merge_registry=registries.merge_registry,
        selector_field_registry=registries.selector_field_registry,
        constraint_registry=registries.constraint_registry,
        step=0,
        strictness=ExecutionStrictness.RESEARCH,
    )

    if should_pass:
        exec_result = execute_program_graph(**exec_kwargs)
        assert exec_result.metrics_ref is not None
        assert exec_result.constraint_report_ref is not None
        assert exec_result.constraint_hard_fail is False
        report_payload = from_canonical_bytes(
            store.get_bytes(exec_result.constraint_report_ref.artifact_id)
        )
        assert report_payload["hard_fail"] is False
        assert report_payload["violations"][0]["violated"] is False
    else:
        exec_result = execute_program_graph(**exec_kwargs)
        assert exec_result.constraint_report_ref is not None
        assert exec_result.constraint_hard_fail is True
        report_payload = from_canonical_bytes(
            store.get_bytes(exec_result.constraint_report_ref.artifact_id)
        )
        assert report_payload["hard_fail"] is True
        assert report_payload["violations"][0]["violated"] is True


def test_soft_constraint_violation_persists_penalty_without_failing_execute(tmp_path) -> None:
    store = FileSystemCAS(tmp_path)
    registries, bundle_ref = _registries_with_constraint(store, ">=")

    policy_bundle = TrinityBundle(
        problem_frame=ProblemFrame(
            problem_id="problem_soft_constraint",
            domain=ProblemDomain.FISCAL,
            soft_constraints=[
                ProblemConstraintSpec(
                    constraint_id="budget_guard",
                    constraint_type=ConstraintType.SOFT,
                    value=Decimal("5"),
                    penalty_weight=Decimal("2.0"),
                )
            ],
        ),
        policy_spec=PolicySpec(policy_id="policy_soft_constraint", interventions=[]),
        model_spec=ModelSpec(
            model_id="model_soft_constraint",
            data_snapshot_ref=CTX_REF,
            registry_bundle_ref=str(bundle_ref.artifact_id),
        ),
    )

    policy_ref = store.put_json(
        policy_bundle,
        PutOptions(
            kind="ir.trinity_bundle",
            media_type="application/json",
            schema=SchemaInfo(
                name="polisyos.ir.TrinityBundle", version=policy_bundle.schema_version
            ),
        ),
    )
    compile_result = compile_foundry(
        store,
        CompileRequest(
            input_kind="trinity",
            policy_ref=policy_ref,
            registry_bundle_ref=bundle_ref,
        ),
    )
    assert compile_result.ok
    program_ref = next(
        ref.ref for ref in compile_result.derived_refs if ref.role == "program_graph"
    )
    exec_plan_ref = compile_result.exec_plan_ref
    assert exec_plan_ref is not None

    base_state = GlobalState.empty(n_agents=1, n_firms=1).replace(
        government_balance=jnp.array(0.0, dtype=jnp.float32)
    )

    exec_result = execute_program_graph(
        store=store,
        program_ref=program_ref,
        exec_plan_ref=exec_plan_ref,
        base_state=base_state,
        mechanism_registry=registries.mechanism_registry,
        slot_registry=registries.slot_registry,
        merge_registry=registries.merge_registry,
        selector_field_registry=registries.selector_field_registry,
        constraint_registry=registries.constraint_registry,
        step=0,
        strictness=ExecutionStrictness.RESEARCH,
    )

    assert exec_result.constraint_report_ref is not None
    assert exec_result.constraint_hard_fail is False
    report_payload = from_canonical_bytes(
        store.get_bytes(exec_result.constraint_report_ref.artifact_id)
    )
    assert report_payload["ok"] is True
    assert report_payload["hard_fail"] is False
    assert report_payload["penalty_total"] == 2.0
    assert report_payload["violations"][0]["severity"] == "soft"
    assert report_payload["violations"][0]["violated"] is True


def _execute_lowered_constraints(
    store: FileSystemCAS,
    *,
    constraints: list[LoweredConstraint],
    checks: list[list[str]],
    order: list[str] | None = None,
    composites: tuple[CompositeConstraint, ...] = (),
    nodes: tuple[ProgramNode, ...] = (),
    edges: tuple[ProgramEdge, ...] = (),
    base_state: GlobalState | None = None,
) -> ExecuteArtifacts:
    ir_ref = store.put_json(
        {"fixture": "constraint_execution_schedule"},
        PutOptions(kind="test.constraint_ir", media_type="application/json"),
    )
    lowered_ref = store.put_json(
        LoweredIR(ir_ref=ir_ref, constraints=constraints, composite_constraints=list(composites)),
        PutOptions(kind="foundry.lowered_ir", media_type="application/json"),
    )
    graph = ProgramGraph(
        ir_ref=ir_ref,
        lowered_ir_ref=LoweredIRRef(artifact_id=lowered_ref.artifact_id),
        nodes=[
            *nodes,
            *(
                ProgramNode(
                    node_id=f"check.{index}",
                    node_kind="op",
                    op=ProgramOp(op_kind="check_constraints", params={"constraint_ids": ids}),
                )
                for index, ids in enumerate(checks)
            ),
        ],
        edges=list(edges),
    )
    graph_ref = store.put_json(
        graph,
        PutOptions(
            kind=ProgramGraph.ARTIFACT_KIND,
            media_type=ProgramGraph.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=ProgramGraph.ARTIFACT_SCHEMA_NAME,
                version=ProgramGraph.ARTIFACT_SCHEMA_VERSION,
            ),
        ),
    )
    plan_ref = store.put_json(
        ExecPlan(
            program_ref=ProgramGraphRef(artifact_id=graph_ref.artifact_id),
            order=[node.node_id for node in graph.nodes] if order is None else order,
        ),
        PutOptions(
            kind=ExecPlan.ARTIFACT_KIND,
            media_type=ExecPlan.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(
                name=ExecPlan.ARTIFACT_SCHEMA_NAME,
                version=ExecPlan.ARTIFACT_SCHEMA_VERSION,
            ),
        ),
    )
    return execute_program_graph(
        store,
        program_ref=graph_ref,
        exec_plan_ref=plan_ref,
        base_state=(
            base_state
            if base_state is not None
            else GlobalState.empty(n_agents=1, n_firms=1).replace(
                government_balance=jnp.array(0.0, dtype=jnp.float32)
            )
        ),
        mechanism_registry=DEFAULT_MECHANISM_REGISTRY,
        slot_registry=DEFAULT_SLOT_REGISTRY,
        merge_registry=DEFAULT_MERGE_RULE_REGISTRY,
        selector_field_registry=DEFAULT_SELECTOR_FIELD_REGISTRY,
        strictness=ExecutionStrictness.RESEARCH,
    )


@pytest.fixture
def budget_floor() -> LoweredConstraint:
    return LoweredConstraint(
        constraint_id="budget_floor",
        severity="hard",
        slot_id="government.balance",
        operator=">=",
        expected="1",
    )


def test_lowered_constraint_checks_keep_early_hard_failure_and_all_penalties(
    tmp_path, budget_floor: LoweredConstraint
) -> None:
    store = FileSystemCAS(tmp_path)
    budget_ceiling = budget_floor.model_copy(update={"constraint_id": "ceiling", "operator": "<="})
    first_soft = budget_floor.model_copy(
        update={"constraint_id": "first_soft", "severity": "soft", "penalty": Decimal("2")}
    )
    second_soft = first_soft.model_copy(
        update={"constraint_id": "second_soft", "penalty": Decimal("3")}
    )
    result = _execute_lowered_constraints(
        store,
        constraints=[budget_floor, first_soft, budget_ceiling, second_soft],
        checks=[["budget_floor", "first_soft"], ["ceiling", "second_soft"]],
    )

    assert result.constraint_hard_fail
    assert result.constraint_report_ref is not None
    payload = from_canonical_bytes(store.get_bytes(result.constraint_report_ref.artifact_id))
    assert payload["ok"] is False and payload["hard_fail"] is True
    assert payload["total_constraints"] == 4
    assert payload["penalty_total"] == 5
    assert {row["constraint_id"]: row["violated"] for row in payload["violations"]} == {
        "budget_floor": True,
        "first_soft": True,
        "ceiling": False,
        "second_soft": True,
    }


@pytest.mark.parametrize(
    ("checks", "order"),
    [
        pytest.param([[]], None, id="missing-check"),
        pytest.param([["budget_floor"], []], ["check.1"], id="omitted-node"),
        pytest.param([["budget_floor", "budget_floor"]], None, id="duplicate-within-node"),
        pytest.param([["budget_floor"], ["budget_floor"]], None, id="duplicate-between-nodes"),
        pytest.param([["budget_floor"]], ["check.0", "check.0"], id="duplicate-execution"),
        pytest.param([["unknown"]], None, id="unknown-check"),
    ],
)
def test_lowered_constraint_checks_require_exact_schedule(
    tmp_path, budget_floor: LoweredConstraint, checks: list[list[str]], order: list[str] | None
) -> None:
    with pytest.raises(MethodExecutionAbortError) as exc:
        _execute_lowered_constraints(
            FileSystemCAS(tmp_path), constraints=[budget_floor], checks=checks, order=order
        )
    assert "program_graph_constraint_schedule_not_established" in exc.value.semantic_input_notes


def test_lowered_constraint_check_without_a_resolvable_slot_refuses(tmp_path, budget_floor) -> None:
    missing_slot = budget_floor.model_copy(update={"slot_id": "government.unknown"})
    with pytest.raises(MethodExecutionAbortError) as exc:
        _execute_lowered_constraints(
            FileSystemCAS(tmp_path), constraints=[missing_slot], checks=[["budget_floor"]]
        )
    assert "program_graph_constraint_evaluation_not_established" in exc.value.semantic_input_notes
    assert "government.unknown" in str(exc.value)


def test_lowered_graph_without_constraints_runs_without_a_registry(tmp_path) -> None:
    result = _execute_lowered_constraints(FileSystemCAS(tmp_path), constraints=[], checks=[[]])

    assert result.constraint_report_ref is None
    assert not result.constraint_hard_fail


def test_lowered_graph_refuses_composite_only_constraints(tmp_path) -> None:
    composite = CompositeConstraint(
        constraint_id="budget_expression_floor",
        expression="0",
        slot_refs=["government.balance"],
        operator=">",
        expected="0",
    )

    with pytest.raises(MethodExecutionAbortError) as exc:
        _execute_lowered_constraints(
            FileSystemCAS(tmp_path), constraints=[], checks=[[]], composites=(composite,)
        )
    assert "program_graph_composite_constraints_unsupported" in exc.value.semantic_input_notes


def _income_subsidy_node(
    store: FileSystemCAS,
    *,
    node_id: str = "apply_subsidy",
    rate: Decimal = Decimal("0.1"),
    mask_id: str | None = None,
) -> ProgramNode:
    params_ref = store.put_json(
        {
            "binding_id": f"binding.{node_id}",
            "mechanism_id": "tax_subsidy",
            "intervention_ids": [node_id],
            "priority": 1,
            "params": {"rate": rate},
            "schedule": {"start_step": 0, "duration_steps": 1},
            "selector": {"kind": "predicate", "field": "id", "operator": "==", "value": "all"},
            "selected_fidelity": "fluid",
        },
        PutOptions(
            kind="foundry.lowered_mechanism_payload",
            media_type="application/json",
            schema=SchemaInfo(name="polisyos.foundry.LoweredMechanismPayload", version="0.2.0"),
        ),
    )
    return ProgramNode(
        node_id=node_id,
        node_kind="op",
        op=ProgramOp(
            op_kind="apply_mechanism", params={} if mask_id is None else {"mask_id": mask_id}
        ),
        mechanism_type="tax_subsidy",
        params_ref=params_ref,
        inputs=["agents.income"],
        outputs=["agents.income", "government.balance"],
    )


@pytest.fixture
def income_check() -> tuple[GlobalState, LoweredConstraint]:
    state = GlobalState.empty(n_agents=2, n_firms=1)
    state = state.replace(agents=state.agents.replace(income=jnp.array([1000.0, 2000.0])))
    constraint = LoweredConstraint(
        constraint_id="income_ceiling",
        slot_id="agents.income",
        severity="hard",
        operator="<=",
        expected=1500,
        aggregation="mean",
    )
    return state, constraint


@pytest.mark.parametrize(
    ("order", "through_merge"),
    [
        pytest.param(["check.0", "apply_subsidy"], False, id="reversed-check"),
        pytest.param(["check.0"], False, id="missing-producer"),
        pytest.param(["apply_subsidy", "apply_subsidy", "check.0"], False, id="duplicate-producer"),
        pytest.param(
            ["merge", "check.0", "apply_subsidy"], True, id="reversed-transitive-producer"
        ),
    ],
)
def test_lowered_constraint_order_refuses_invalid_required_predecessors(
    tmp_path, income_check, order: list[str], through_merge: bool
) -> None:
    store = FileSystemCAS(tmp_path)
    state, constraint = income_check
    subsidy = _income_subsidy_node(store)
    if through_merge:
        merge = ProgramNode(node_id="merge", node_kind="op", op=ProgramOp(op_kind="merge_state"))
        nodes = (subsidy, merge)
        edges = (
            ProgramEdge(src=subsidy.node_id, dst="merge"),
            ProgramEdge(src="merge", dst="check.0"),
        )
    else:
        nodes = (subsidy,)
        edges = (ProgramEdge(src=subsidy.node_id, dst="check.0"),)

    with pytest.raises(MethodExecutionAbortError) as exc:
        _execute_lowered_constraints(
            store,
            constraints=[constraint],
            checks=[[constraint.constraint_id]],
            nodes=nodes,
            edges=edges,
            base_state=state,
            order=order,
        )
    assert "program_graph_constraint_schedule_not_established" in exc.value.semantic_input_notes


def test_lowered_constraint_order_refuses_a_failed_required_predecessor(tmp_path, income_check):
    store = FileSystemCAS(tmp_path)
    state, constraint = income_check
    broken_subsidy = _income_subsidy_node(store).model_copy(update={"params_ref": None})

    with pytest.raises(MethodExecutionAbortError) as exc:
        _execute_lowered_constraints(
            store,
            constraints=[constraint],
            checks=[[constraint.constraint_id]],
            nodes=(broken_subsidy,),
            edges=(ProgramEdge(src=broken_subsidy.node_id, dst="check.0"),),
            base_state=state,
        )
    assert "program_graph_constraint_evaluation_not_established" in exc.value.semantic_input_notes
    assert "missing params_ref" in str(exc.value)


@pytest.mark.parametrize(
    ("edge", "order", "observed_income"),
    [
        pytest.param(
            ProgramEdge(src="apply_subsidy", dst="check.0"),
            ["apply_subsidy", "check.0"],
            1650,
            id="poststate-dependency",
        ),
        pytest.param(
            ProgramEdge(src="apply_subsidy", dst="check.0", relation="annotation"),
            ["check.0", "apply_subsidy"],
            1500,
            id="non-ordering-relation",
        ),
        pytest.param(
            ProgramEdge(src="check.0", dst="apply_subsidy"),
            ["check.0", "apply_subsidy"],
            1500,
            id="explicit-prestate-check",
        ),
    ],
)
def test_lowered_constraint_order_reads_the_declared_state(
    tmp_path, income_check, edge: ProgramEdge, order: list[str], observed_income: int
) -> None:
    store = FileSystemCAS(tmp_path)
    state, constraint = income_check
    result = _execute_lowered_constraints(
        store,
        constraints=[constraint],
        checks=[[constraint.constraint_id]],
        nodes=(_income_subsidy_node(store),),
        edges=(edge,),
        base_state=state,
        order=order,
    )

    assert result.constraint_hard_fail is (observed_income > 1500)
    assert result.constraint_report_ref is not None
    payload = from_canonical_bytes(store.get_bytes(result.constraint_report_ref.artifact_id))
    assert Decimal(payload["violations"][0]["actual"]) == observed_income
    poststate = apply_state_delta(
        store,
        base_state=state,
        state_delta_ref=result.state_delta_ref,
        slot_registry=DEFAULT_SLOT_REGISTRY,
        merge_registry=DEFAULT_MERGE_RULE_REGISTRY,
    )
    assert float(jnp.mean(poststate.agents.income)) == 1650


@pytest.mark.parametrize(
    ("writer_link", "observed_income"),
    [
        pytest.param(ProgramEdge(src="apply_subsidy", dst="mask"), 1650, id="mask-dependency"),
        pytest.param(None, 1500, id="no-dependency"),
        pytest.param(
            ProgramEdge(src="apply_subsidy", dst="mask", relation="annotation"),
            1500,
            id="descriptive-mask-link",
        ),
        pytest.param(
            ProgramEdge(src="apply_subsidy", dst="apply_masked"),
            1650,
            id="existing-masked-application-dependency",
        ),
    ],
)
def test_lowered_constraint_order_reads_pending_writes_across_a_mask(
    tmp_path,
    income_check: tuple[GlobalState, LoweredConstraint],
    writer_link: ProgramEdge | None,
    observed_income: int,
) -> None:
    store = FileSystemCAS(tmp_path)
    state, constraint = income_check
    mask = ProgramNode(
        node_id="mask",
        node_kind="op",
        op=ProgramOp(
            op_kind="make_mask",
            params={
                "selector": {"kind": "predicate", "field": "id", "operator": "==", "value": "all"}
            },
        ),
    )
    edges = (ProgramEdge(src="mask", dst="check.0"), ProgramEdge(src="mask", dst="apply_masked"))
    if writer_link is not None:
        edges = (*edges, writer_link)

    result = _execute_lowered_constraints(
        store,
        constraints=[constraint],
        checks=[[constraint.constraint_id]],
        nodes=(
            _income_subsidy_node(store),
            mask,
            _income_subsidy_node(store, node_id="apply_masked", rate=Decimal("0"), mask_id="mask"),
        ),
        edges=edges,
        base_state=state,
        order=["apply_subsidy", "mask", "check.0", "apply_masked"],
    )

    assert result.constraint_hard_fail is (observed_income > 1500)
    assert result.constraint_report_ref is not None
    payload = from_canonical_bytes(store.get_bytes(result.constraint_report_ref.artifact_id))
    assert Decimal(payload["violations"][0]["actual"]) == observed_income
    poststate = apply_state_delta(
        store,
        base_state=state,
        state_delta_ref=result.state_delta_ref,
        slot_registry=DEFAULT_SLOT_REGISTRY,
        merge_registry=DEFAULT_MERGE_RULE_REGISTRY,
    )
    assert float(jnp.mean(poststate.agents.income)) == 1650
