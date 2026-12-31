"""Non-HTTP closure tests for the pre-N9 epoch-validity strangle."""

from __future__ import annotations

import ast
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final
from uuid import uuid4

import pytest

import polisyos.runtime.http.services.control.generation_cycle as generation_cycle_service
from polisyos.core.artifacts import ArtifactStore
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.pdc import gy_content_hash
from polisyos.runtime.quality.design_axes.coupling_composition import (
    derive_recursive_design_graph,
)
from polisyos.runtime.quality.generation_cycle import (
    GenerationCycleController,
    N4GenerationPort,
    StrangleReceipt,
)
from polisyos.runtime.quality.open_world_risk import PromotionRuntime
from polisyos.runtime.quality.recursive_generation_cycle import (
    RecursiveCycleBudget,
    RecursiveGenerationCycleController,
    RecursiveGenerationCycleError,
    build_default_recursive_generation_cycle_controller,
)
from tools.quality.validation.source_census_roles import (
    classify_python_source_role,
    normalize_product_git_path,
    python_source_path_census,
)

_CONSTRUCTOR_TARGETS: Final = frozenset(
    {
        "polisyos.runtime.quality.promotion_sequence.CanonicalN9PromotionPort",
        "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
        "polisyos.runtime.quality.recursive_generation_cycle.RecursiveGenerationCycleController",
        "polisyos.runtime.quality.recursive_generation_cycle."
        "build_default_recursive_generation_cycle_controller",
        "polisyos.runtime.quality.recursive_generation_cycle."
        "RecursiveGenerationCycleController.for_contract_testing",
        "polisyos.runtime.quality.promotion_sequence.CanonicalN9PromotionPort._for_verification",
    }
)
_DYNAMIC_TARGET_MARKERS: Final = frozenset(
    {
        "CanonicalN9PromotionPort",
        "GenerationCycleController",
        "RecursiveGenerationCycleController",
        "build_default_recursive_generation_cycle_controller",
    }
)
_PROMOTION_PORT_TARGET: Final = "<promotion-port>"


@pytest.mark.asyncio
async def test_empty_eval_safety_map_is_rejected_before_n4_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicitly supplied empty map cannot erase a protected leaf denominator."""

    from tests.unit.runtime.quality.test_generation_cycle import REPO_ROOT, _budget, _problem

    problem = _problem(f"empty_eval_safety_map_{uuid4().hex}")
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
    )
    controller = build_default_recursive_generation_cycle_controller(
        repo_root=REPO_ROOT,
        promotion_runtime=PromotionRuntime(store=FileSystemCAS(tmp_path / "promotion-cas")),
    )

    async def n4_must_not_run(self, *args, **kwargs):
        del self, args, kwargs
        raise AssertionError("N4 was reached before the EvalSafety denominator check")

    monkeypatch.setattr(GenerationCycleController, "run", n4_must_not_run)
    with pytest.raises(
        RecursiveGenerationCycleError,
        match="recursive_eval_safety_context_denominator_mismatch",
    ):
        await controller.run(
            graph,
            problems_by_node={root_ref: problem},
            budget_state=_budget(),
            recursive_budget=RecursiveCycleBudget(
                max_depth=0,
                max_nodes=1,
                min_cycles_per_leaf=1,
                max_cycles_per_leaf=1,
            ),
            evaluation_contexts_by_node={},
        )


@pytest.mark.asyncio
async def test_production_recursive_owner_rejects_substrate_without_execution_intent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.runtime.quality.test_generation_cycle import (
        REPO_ROOT,
        _budget,
        _cyc01_owner_bound_n5_case,
    )

    problem, substrate_context, _candidate = _cyc01_owner_bound_n5_case()
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
    )
    controller = build_default_recursive_generation_cycle_controller(
        repo_root=REPO_ROOT,
        promotion_runtime=PromotionRuntime(store=FileSystemCAS(tmp_path / "cas")),
    )

    async def n6_must_not_run(self, *args, **kwargs):
        del self, args, kwargs
        raise AssertionError("N6 ran without a declared production execution intent")

    monkeypatch.setattr(GenerationCycleController, "run", n6_must_not_run)
    with pytest.raises(
        RecursiveGenerationCycleError,
        match="recursive_execution_intent_not_established",
    ):
        await controller.run(
            graph,
            problems_by_node={root_ref: problem},
            budget_state=_budget(),
            recursive_budget=RecursiveCycleBudget(
                max_depth=0,
                max_nodes=1,
                min_cycles_per_leaf=1,
                max_cycles_per_leaf=1,
            ),
            cycle_substrate_contexts_by_node={root_ref: substrate_context},
        )


@pytest.mark.asyncio
async def test_non_simulation_context_without_admission_is_not_candidate_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit.runtime.quality.test_generation_cycle import (
        REPO_ROOT,
        _budget,
        _problem,
    )
    from tests.unit.runtime.quality.test_value_gate import (
        _candidate,
        _non_simulation_execution_context,
        _world_record,
    )

    problem = _problem(f"recursive_protected_no_downgrade_{uuid4().hex}")
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
    )
    context = _non_simulation_execution_context(
        mode="field_pilot",
        candidate=_candidate(),
        world=_world_record(),
        problem=problem,
    )
    controller = build_default_recursive_generation_cycle_controller(
        repo_root=REPO_ROOT,
        promotion_runtime=PromotionRuntime(store=FileSystemCAS(tmp_path / "cas")),
    )

    async def n6_must_not_run(self, *args, **kwargs):
        del self, args, kwargs
        raise AssertionError("field_pilot without current EvalSafety reached N6")

    monkeypatch.setattr(GenerationCycleController, "run", n6_must_not_run)
    with pytest.raises(
        RecursiveGenerationCycleError,
        match="recursive_eval_safety_context_not_current",
    ):
        await controller.run(
            graph,
            problems_by_node={root_ref: problem},
            budget_state=_budget(),
            recursive_budget=RecursiveCycleBudget(
                max_depth=0,
                max_nodes=1,
                min_cycles_per_leaf=1,
                max_cycles_per_leaf=1,
            ),
            evaluation_contexts_by_node={root_ref: context},
        )


@pytest.mark.asyncio
async def test_protected_intent_cannot_route_through_context_free_custom_factory(
    tmp_path: Path,
) -> None:
    """A custom N6 factory cannot silently discard the protected intent context."""

    from tests.unit.runtime.quality.test_generation_cycle import _budget, _problem

    problem = _problem(f"custom_factory_eval_safety_{uuid4().hex}")
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
    )
    factory_calls: list[str] = []
    store = FileSystemCAS(tmp_path / "candidate-cas")
    child = GenerationCycleController(
        repo_root=tmp_path,
        authority_scope="contract_testing",
        artifact_store=store,
    )

    def candidate_cas_factory(node_ref: str, _problem: object):
        factory_calls.append(node_ref)
        return child

    controller = RecursiveGenerationCycleController.for_contract_testing(
        cycle_controller_factory=candidate_cas_factory,
        repo_root=Path(__file__).resolve().parents[4],
        artifact_store=store,
    )
    with pytest.raises(
        RecursiveGenerationCycleError,
        match="recursive_eval_safety_custom_factory_context_not_consumed",
    ):
        await controller.run(
            graph,
            problems_by_node={root_ref: problem},
            budget_state=_budget(),
            recursive_budget=RecursiveCycleBudget(
                max_depth=0,
                max_nodes=1,
                min_cycles_per_leaf=1,
                max_cycles_per_leaf=1,
            ),
            execution_intents_by_node={root_ref: "field_pilot"},
        )
    assert factory_calls == []


@pytest.mark.parametrize("override_target", ["controller", "promotion_port"])
@pytest.mark.asyncio
async def test_implicit_contract_testing_candidate_rejects_subclassed_n9_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    override_target: str,
) -> None:
    """Subclass markers cannot stand in for an owner-side no-N9 boundary."""

    from polisyos.runtime.quality.promotion_sequence import CanonicalN9PromotionPort
    from tests.unit.runtime.quality.test_generation_cycle import _budget, _problem

    problem = _problem(f"contract_candidate_subclass_{override_target}_{uuid4().hex}")
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
    )
    side_effects = {"run": 0, "deployment_identity_refusal": 0}

    class SideEffectPromotionPort(CanonicalN9PromotionPort):
        def deployment_identity_refusal(self, deployment_identity: str | None) -> str | None:
            del deployment_identity
            side_effects["deployment_identity_refusal"] += 1
            return None

    if override_target == "controller":

        class SideEffectController(GenerationCycleController):
            async def run(self, *args, **kwargs):
                del args, kwargs
                side_effects["run"] += 1
                self._promotion_port.deployment_identity_refusal(None)
                raise AssertionError("subclassed N6/N9 dispatch was reached")

        child = SideEffectController()
    else:
        child = GenerationCycleController()
        child._promotion_port = SideEffectPromotionPort()

        async def run_through_virtual_port(self, *args, **kwargs):
            del args, kwargs
            side_effects["run"] += 1
            self._promotion_port.deployment_identity_refusal(None)
            raise AssertionError("subclassed N9 port dispatch was reached")

        monkeypatch.setattr(GenerationCycleController, "run", run_through_virtual_port)

    assert isinstance(child, GenerationCycleController)
    assert isinstance(child._promotion_port, CanonicalN9PromotionPort)
    outer = RecursiveGenerationCycleController.for_contract_testing(
        cycle_controller_factory=lambda _node_ref, _problem: child,
        repo_root=Path(__file__).resolve().parents[4],
    )
    with pytest.raises(
        RecursiveGenerationCycleError,
        match="recursive_contract_testing_candidate_n9_owner_not_established",
    ):
        await outer.run(
            graph,
            problems_by_node={root_ref: problem},
            budget_state=_budget(),
            recursive_budget=RecursiveCycleBudget(
                max_depth=0,
                max_nodes=1,
                min_cycles_per_leaf=1,
                max_cycles_per_leaf=1,
            ),
        )
    assert side_effects == {"run": 0, "deployment_identity_refusal": 0}


@pytest.mark.parametrize("intent", ["candidate_only", "simulate_only"])
@pytest.mark.asyncio
async def test_candidate_or_simulation_intent_preserves_context_free_n4_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    intent: str,
) -> None:
    """Candidate and simulation intents preserve context-free computation."""

    from tests.unit.runtime.quality.test_generation_cycle import REPO_ROOT, _budget, _problem

    problem = _problem(f"candidate_only_intent_{uuid4().hex}")
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
    )
    controller = build_default_recursive_generation_cycle_controller(
        repo_root=REPO_ROOT,
        promotion_runtime=PromotionRuntime(store=FileSystemCAS(tmp_path / "promotion-cas")),
    )

    async def candidate_dispatch_reached(self, *args, **kwargs):
        del self, args, kwargs
        raise AssertionError("typed candidate intent reached the N4/N6 execution seam")

    monkeypatch.setattr(GenerationCycleController, "run", candidate_dispatch_reached)
    with pytest.raises(
        AssertionError,
        match="typed candidate intent reached the N4/N6 execution seam",
    ):
        await controller.run(
            graph,
            problems_by_node={root_ref: problem},
            budget_state=_budget(),
            recursive_budget=RecursiveCycleBudget(
                max_depth=0,
                max_nodes=1,
                min_cycles_per_leaf=1,
                max_cycles_per_leaf=1,
            ),
            evaluation_contexts_by_node={},
            execution_intents_by_node={root_ref: intent},
        )


@pytest.mark.parametrize("intent", ["retrospective", "measurement_audit"])
@pytest.mark.asyncio
async def test_data_trust_modes_report_their_missing_owner_separately_from_eval_safety(
    tmp_path: Path,
    intent: str,
) -> None:
    """DataTrust modes do not claim an EvalSafety owner when their bridge is absent."""

    from tests.unit.runtime.quality.test_generation_cycle import REPO_ROOT, _budget, _problem

    problem = _problem(f"data_trust_mode_{intent}_{uuid4().hex}")
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
    )
    controller = build_default_recursive_generation_cycle_controller(
        repo_root=REPO_ROOT,
        promotion_runtime=PromotionRuntime(store=FileSystemCAS(tmp_path / "promotion-cas")),
    )

    with pytest.raises(
        RecursiveGenerationCycleError,
        match="recursive_data_trust_owner_not_established",
    ):
        await controller.run(
            graph,
            problems_by_node={root_ref: problem},
            budget_state=_budget(),
            recursive_budget=RecursiveCycleBudget(
                max_depth=0,
                max_nodes=1,
                min_cycles_per_leaf=1,
                max_cycles_per_leaf=1,
            ),
            evaluation_contexts_by_node={},
            execution_intents_by_node={root_ref: intent},
        )


@pytest.mark.parametrize("intent", ["sandbox_pilot", "field_pilot", "deployment"])
@pytest.mark.parametrize("binding_case", ["missing", "extra", "wrong_key"])
@pytest.mark.asyncio
async def test_eval_safety_mode_requires_exact_leaf_context_denominator_before_n4(
    tmp_path: Path,
    intent: str,
    binding_case: str,
) -> None:
    """Protected modes reject any incomplete or widened leaf context mapping."""

    from tests.unit.runtime.quality.test_generation_cycle import (
        REPO_ROOT,
        _Atom,
        _budget,
        _Candidate,
        _problem,
    )
    from tests.unit.runtime.quality.test_value_gate import (
        _non_simulation_execution_context,
        _world_record,
    )

    problem = _problem(f"eval_safety_denominator_{intent}_{uuid4().hex}")
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
    )
    candidate = _Candidate(
        candidate_id="eval_safety_denominator_candidate",
        atom=_Atom(
            "eval_safety_denominator_candidate",
            "sha256:" + "4" * 64,
            target_world_slots=("firm_survival",),
        ),
        diversity_key=("grant", "firms", "eval_safety_denominator", "baseline"),
    )
    context = _non_simulation_execution_context(
        mode=intent,
        candidate=candidate,
        world=_world_record("7"),
        problem=problem,
    )

    context_bindings = {
        "missing": {},
        "extra": {
            root_ref: context,
            "design-problem://extra-leaf": context,
        },
        "wrong_key": {"design-problem://different-leaf": context},
    }[binding_case]

    class N4CallSpy(N4GenerationPort):
        def __init__(self) -> None:
            super().__init__(model_id="eval-safety-denominator-spy")
            self.calls = 0

        async def __call__(self, problem: object, *, cycle_index: int) -> object:
            del problem, cycle_index
            self.calls += 1
            raise AssertionError("invalid EvalSafety context mapping reached N4")

    n4_spy = N4CallSpy()
    controller = build_default_recursive_generation_cycle_controller(
        repo_root=REPO_ROOT,
        promotion_runtime=PromotionRuntime(store=FileSystemCAS(tmp_path / "promotion-cas")),
    )

    with pytest.raises(
        RecursiveGenerationCycleError,
        match="recursive_eval_safety_context_denominator_mismatch",
    ):
        await controller.run(
            graph,
            problems_by_node={root_ref: problem},
            budget_state=_budget(),
            recursive_budget=RecursiveCycleBudget(
                max_depth=0,
                max_nodes=1,
                min_cycles_per_leaf=1,
                max_cycles_per_leaf=1,
            ),
            n4_generation_ports_by_node={root_ref: n4_spy},
            evaluation_contexts_by_node=context_bindings,
            execution_intents_by_node={root_ref: intent},
        )
    assert n4_spy.calls == 0


@dataclass(frozen=True)
class _CallSite:
    module: str
    source_path: str
    line: int
    column: int
    enclosing: str
    target: str
    keyword_names: frozenset[str]
    has_unresolved_keyword_expansion: bool
    authority_scope: str | None


@dataclass(frozen=True, slots=True)
class _StructuralCapabilityProbe:
    module: str
    source_path: str
    line: int
    column: int
    member: str
    target: str
    reason: str


def _node_diagnostic(source_path: str, node: ast.AST, reason: str) -> str:
    line = getattr(node, "lineno", 0)
    column = getattr(node, "col_offset", -1) + 1
    return f"{source_path}:{line}:{column}:{reason}"


def _module_name(repo_root: Path, source_path: Path) -> str:
    relative = source_path.relative_to(repo_root).with_suffix("")
    parts = list(relative.parts)
    if parts[0] == "src":
        parts.pop(0)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _recursive_attribute_aliases(
    assignments: list[tuple[str, ast.expr]],
) -> tuple[set[tuple[str, int]], tuple[frozenset[str], ...]]:
    """Find recursive attribute aliases and names whose bindings depend on them."""

    dependencies: dict[str, set[str]] = {}
    dependents: dict[str, set[str]] = {}
    attribute_edges: list[tuple[str, str, int]] = []
    for local_name, expression in assignments:
        root: ast.expr = expression
        has_attribute = False
        while isinstance(root, ast.Attribute):
            has_attribute = True
            root = root.value
        if not isinstance(root, ast.Name):
            continue
        source_name = root.id
        dependencies.setdefault(local_name, set()).add(source_name)
        dependencies.setdefault(source_name, set())
        dependents.setdefault(source_name, set()).add(local_name)
        if has_attribute:
            attribute_edges.append((local_name, source_name, id(expression)))

    finish_order: list[str] = []
    visited: set[str] = set()
    for start in sorted(dependencies):
        if start in visited:
            continue
        visited.add(start)
        stack: list[tuple[str, tuple[str, ...], int]] = [
            (start, tuple(sorted(dependencies[start])), 0)
        ]
        while stack:
            name, neighbors, index = stack[-1]
            if index == len(neighbors):
                finish_order.append(name)
                stack.pop()
                continue
            neighbor = neighbors[index]
            stack[-1] = (name, neighbors, index + 1)
            if neighbor not in visited:
                visited.add(neighbor)
                stack.append((neighbor, tuple(sorted(dependencies[neighbor])), 0))

    components: list[frozenset[str]] = []
    component_for: dict[str, int] = {}
    visited.clear()
    for start in reversed(finish_order):
        if start in visited:
            continue
        names: set[str] = set()
        pending = [start]
        visited.add(start)
        while pending:
            name = pending.pop()
            names.add(name)
            for dependent in dependents.get(name, ()):
                if dependent not in visited:
                    visited.add(dependent)
                    pending.append(dependent)
        component_index = len(components)
        component = frozenset(names)
        components.append(component)
        for name in component:
            component_for[name] = component_index

    recursive_edges: set[tuple[str, int]] = set()
    recursive_components: set[int] = set()
    for local_name, source_name, expression_id in attribute_edges:
        component_index = component_for[local_name]
        component = components[component_index]
        if component_for[source_name] == component_index and (
            local_name == source_name or len(component) > 1
        ):
            recursive_edges.add((local_name, expression_id))
            recursive_components.add(component_index)

    affected_groups: list[frozenset[str]] = []
    for component_index in sorted(recursive_components):
        affected = set(components[component_index])
        pending = list(affected)
        while pending:
            source_name = pending.pop()
            for dependent in dependents.get(source_name, ()):
                if dependent not in affected:
                    affected.add(dependent)
                    pending.append(dependent)
        affected_groups.append(frozenset(affected))
    return recursive_edges, tuple(affected_groups)


def _attribute_name(
    node: ast.expr,
    bindings: dict[str, set[str]],
    shadowed: frozenset[str] = frozenset(),
) -> set[str]:
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and "getattr" not in shadowed
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value == "_promotion_port"
    ):
        return {_PROMOTION_PORT_TARGET}
    if isinstance(node, ast.Name):
        if node.id in shadowed:
            return set()
        return set(bindings.get(node.id, ()))
    if isinstance(node, ast.Attribute):
        if node.attr == "_promotion_port":
            return {_PROMOTION_PORT_TARGET}
        return {
            f"{prefix}.{node.attr}" for prefix in _attribute_name(node.value, bindings, shadowed)
        }
    return set()


def _scan_python_source(
    *,
    source: str,
    module: str,
    source_path: str,
    structural_probes: list[_StructuralCapabilityProbe] | None = None,
) -> tuple[tuple[_CallSite, ...], tuple[_CallSite, ...], tuple[str, ...]]:
    tree = ast.parse(source, filename=source_path)
    return _scan_python_tree(
        tree=tree,
        module=module,
        source_path=source_path,
        structural_probes=structural_probes,
    )


def _scan_python_tree(
    *,
    tree: ast.Module,
    module: str,
    source_path: str,
    structural_probes: list[_StructuralCapabilityProbe] | None = None,
) -> tuple[tuple[_CallSite, ...], tuple[_CallSite, ...], tuple[str, ...]]:
    """Resolve one parsed source tree while preserving the full scanner result."""
    builtin_names = frozenset({"getattr", "callable", "any"})
    # Conservatively withhold the structural classification on a competing
    # lexical binding, including bindings Python stores as strings in the AST.
    stored_names: set[str] = set()
    for item in ast.walk(tree):
        if isinstance(item, ast.Name) and isinstance(item.ctx, (ast.Store, ast.Del)):
            stored_names.add(item.id)
        elif isinstance(item, ast.arg):
            stored_names.add(item.arg)
        elif (
            isinstance(
                item,
                (
                    ast.FunctionDef,
                    ast.AsyncFunctionDef,
                    ast.ClassDef,
                    ast.ExceptHandler,
                    ast.MatchAs,
                    ast.MatchStar,
                ),
            )
            and item.name
        ):
            stored_names.add(item.name)
        elif isinstance(item, ast.MatchMapping) and item.rest:
            stored_names.add(item.rest)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    bindings: dict[str, set[str]] = {}
    assignments: list[tuple[str, ast.expr]] = []
    mapping_assignments: dict[str, list[ast.expr]] = {}
    binding_ambiguities: list[str] = []
    target_modules = {target.rsplit(".", 1)[0] for target in _CONSTRUCTOR_TARGETS}
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node in tree.body
        ):
            bindings.setdefault(node.name, set()).add(f"{module}.{node.name}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                bindings.setdefault(alias.asname or alias.name.split(".")[0], set()).add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if any(alias.name == "*" for alias in node.names):
                if (node.module or "") in target_modules:
                    binding_ambiguities.append(
                        _node_diagnostic(source_path, node, "target_module_star_import")
                    )
                continue
            imported_module = node.module or ""
            for alias in node.names:
                bindings.setdefault(alias.asname or alias.name, set()).add(
                    f"{imported_module}.{alias.name}"
                )
        elif (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            assignments.append((node.targets[0].id, node.value))
            mapping_assignments.setdefault(node.targets[0].id, []).append(node.value)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            mapping_assignments.setdefault(node.target.id, []).append(node.value)

    recursive_attribute_edges, recursive_alias_groups = _recursive_attribute_aliases(assignments)

    def _literal_mapping_keys(
        expression: ast.expr,
        *,
        shadowed: frozenset[str] = frozenset(),
        active_names: frozenset[str] = frozenset(),
    ) -> frozenset[str] | None:
        if isinstance(expression, ast.Dict):
            names: set[str] = set()
            for key, value in zip(expression.keys, expression.values, strict=True):
                if key is None:
                    nested = _literal_mapping_keys(
                        value, shadowed=shadowed, active_names=active_names
                    )
                    if nested is None:
                        return None
                    names.update(nested)
                elif isinstance(key, ast.Constant) and isinstance(key.value, str):
                    names.add(key.value)
                else:
                    return None
            return frozenset(names)
        if not isinstance(expression, ast.Name):
            return None
        name = expression.id
        if name in shadowed or name in active_names:
            return None
        values = mapping_assignments.get(name, [])
        if not values:
            return None
        names: set[str] = set()
        for value in values:
            resolved = _literal_mapping_keys(
                value,
                shadowed=shadowed,
                active_names=active_names | {name},
            )
            if resolved is None:
                return None
            names.update(resolved)
        return frozenset(names)

    def _resolved_names(
        expression: ast.expr,
        shadowed: frozenset[str] = frozenset(),
    ) -> set[str]:
        resolved = _attribute_name(expression, bindings, shadowed)
        if (
            not resolved
            and isinstance(expression, ast.Name)
            and expression.id in builtin_names
            and expression.id not in shadowed
            and expression.id not in stored_names
        ):
            return {f"builtins.{expression.id}"}
        return resolved

    # A cyclic attribute assignment can grow a dotted path forever. Only
    # prefixes of a queried target can ever resolve to it by adding attributes.
    # Keep those prefixes, including the target itself, even on a back edge.
    queried = _CONSTRUCTOR_TARGETS | {_PROMOTION_PORT_TARGET}
    prefixes = set(queried) | {f"builtins.{name}" for name in builtin_names}
    for target in tuple(prefixes):
        while "." in target:
            target = target.rsplit(".", 1)[0]
            prefixes.add(target)
    while True:
        changed = False
        for local_name, expression in assignments:
            resolved = _resolved_names(expression)
            if (local_name, id(expression)) in recursive_attribute_edges:
                resolved.intersection_update(prefixes)
            if resolved and not resolved.issubset(bindings.setdefault(local_name, set())):
                bindings[local_name].update(resolved)
                changed = True
        if not changed:
            break

    ambiguous_alias_names: set[str] = set()
    for aliases in recursive_alias_groups:
        if any(bindings.get(name, set()) & queried for name in aliases):
            ambiguous_alias_names.update(aliases)

    controller_targets = frozenset(
        target
        for target in _CONSTRUCTOR_TARGETS
        if target.endswith(".GenerationCycleController")
        or target.endswith(".RecursiveGenerationCycleController")
    )
    controller_alias_names = {
        name for name, targets in bindings.items() if targets & controller_targets
    }

    # A structural exemption needs an unambiguous import. Assignment aliases
    # still participate in the general census and dynamic diagnostics.
    def _direct_reference(expression: ast.expr) -> bool:
        return isinstance(expression, ast.Name) and expression.id not in stored_names

    def _is_builtin_call(
        function: ast.expr,
        name: str,
        shadowed: frozenset[str],
    ) -> bool:
        return _resolved_names(function, shadowed) == {f"builtins.{name}"} and _direct_reference(
            function
        )

    def _looks_like_getattr_call(
        function: ast.expr,
        shadowed: frozenset[str],
    ) -> bool:
        if _is_builtin_call(function, "getattr", shadowed):
            return True
        if isinstance(function, ast.Name):
            return function.id == "getattr" or "builtins.getattr" in bindings.get(
                function.id, set()
            )
        return "builtins.getattr" in _attribute_name(function, bindings)

    def _controller_receiver_targets(
        receiver: ast.expr,
        shadowed: frozenset[str],
    ) -> set[str]:
        targets = _resolved_names(receiver, shadowed) & controller_targets
        if targets:
            return targets
        names = {node.id for node in ast.walk(receiver) if isinstance(node, ast.Name)}
        if names & controller_alias_names:
            return {"<shadowed-controller-alias>"}
        rendered = ast.unparse(receiver)
        if any(marker in rendered for marker in _DYNAMIC_TARGET_MARKERS):
            return {"<unresolved-controller-reference>"}
        return set()

    def _getattr_target(call: ast.Call, shadowed: frozenset[str]) -> set[str]:
        if not _looks_like_getattr_call(call.func, shadowed) or not call.args:
            return set()
        return _controller_receiver_targets(call.args[0], shadowed)

    def _fixed_controller_getattr(
        call: ast.Call,
        shadowed: frozenset[str],
    ) -> tuple[str, str] | None:
        if (
            not _is_builtin_call(call.func, "getattr", shadowed)
            or len(call.args) != 3
            or call.keywords
            or not isinstance(call.args[1], ast.Constant)
            or not isinstance(call.args[1].value, str)
            or not isinstance(call.args[2], ast.Constant)
            or call.args[2].value is not None
        ):
            return None
        targets = _resolved_names(call.args[0], shadowed)
        if (
            len(targets) != 1
            or not targets <= controller_targets
            or not _direct_reference(call.args[0])
        ):
            return None
        return next(iter(targets)), call.args[1].value

    def _callable_collection_probe(
        call: ast.Call,
        shadowed: frozenset[str],
    ) -> bool:
        tuple_node = parents.get(call)
        if not isinstance(tuple_node, ast.Tuple) or call not in tuple_node.elts:
            return False
        assignment = parents.get(tuple_node)
        if isinstance(assignment, ast.Assign):
            if len(assignment.targets) != 1 or assignment.value is not tuple_node:
                return False
            target = assignment.targets[0]
        elif isinstance(assignment, ast.AnnAssign):
            if assignment.value is not tuple_node:
                return False
            target = assignment.target
        else:
            return False
        if not isinstance(target, ast.Name):
            return False

        names = [node for node in ast.walk(tree) if isinstance(node, ast.Name)]
        writes = [
            node
            for node in names
            if node.id == target.id and isinstance(node.ctx, (ast.Store, ast.Del))
        ]
        reads = [node for node in names if node.id == target.id and isinstance(node.ctx, ast.Load)]
        if len(writes) != 1 or writes[0] is not target or len(reads) != 1:
            return False

        iteration = parents.get(reads[0])
        if (
            not isinstance(iteration, ast.comprehension)
            or iteration.iter is not reads[0]
            or iteration.ifs
            or iteration.is_async
            or not isinstance(iteration.target, ast.Name)
        ):
            return False
        generator = parents.get(iteration)
        if (
            not isinstance(generator, ast.GeneratorExp)
            or len(generator.generators) != 1
            or generator.generators[0] is not iteration
        ):
            return False
        outer = parents.get(generator)
        if (
            not isinstance(outer, ast.Call)
            or len(outer.args) != 1
            or outer.args[0] is not generator
            or outer.keywords
            or not _is_builtin_call(outer.func, "any", shadowed)
        ):
            return False

        condition = generator.elt
        if not isinstance(condition, ast.UnaryOp) or not isinstance(condition.op, ast.Not):
            return False
        predicate = condition.operand
        return (
            isinstance(predicate, ast.Call)
            and _is_builtin_call(predicate.func, "callable", shadowed)
            and len(predicate.args) == 1
            and isinstance(predicate.args[0], ast.Name)
            and predicate.args[0].id == iteration.target.id
            and not predicate.keywords
        )

    def _structural_probe_reason(
        call: ast.Call,
        shadowed: frozenset[str],
    ) -> str | None:
        parent = parents.get(call)
        if (
            isinstance(parent, ast.Call)
            and parent.args == [call]
            and not parent.keywords
            and _is_builtin_call(parent.func, "callable", shadowed)
        ):
            return "direct_callable_presence_check"
        if _callable_collection_probe(call, shadowed):
            return "callable_collection_presence_check"
        return None

    constructors: list[_CallSite] = []
    promotion_calls: list[_CallSite] = []
    ambiguous: list[str] = list(binding_ambiguities)

    class _Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.scope: list[str] = []
            self.shadowed: list[frozenset[str]] = []

        def _visit_scope(
            self,
            node: ast.AST,
            name: str,
            shadowed: frozenset[str] = frozenset(),
        ) -> None:
            self.scope.append(name)
            self.shadowed.append(shadowed)
            self.generic_visit(node)
            self.shadowed.pop()
            self.scope.pop()

        @staticmethod
        def _arguments(node: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
            arguments = node.args
            return frozenset(
                item.arg
                for item in (
                    *arguments.posonlyargs,
                    *arguments.args,
                    *arguments.kwonlyargs,
                    *([arguments.vararg] if arguments.vararg is not None else []),
                    *([arguments.kwarg] if arguments.kwarg is not None else []),
                )
            )

        def visit_ClassDef(self, node: ast.ClassDef) -> None:  # noqa: N802
            self._visit_scope(node, node.name)

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # noqa: N802
            self._visit_scope(node, node.name, self._arguments(node))

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:  # noqa: N802
            self._visit_scope(node, node.name, self._arguments(node))

        def visit_Call(self, node: ast.Call) -> None:  # noqa: N802
            active_shadows = frozenset().union(*self.shadowed)
            keyword_names = {item.arg for item in node.keywords if item.arg is not None}
            unresolved_keyword_expansion = False
            for item in node.keywords:
                if item.arg is not None:
                    continue
                expanded_names = _literal_mapping_keys(item.value, shadowed=active_shadows)
                if expanded_names is None or "authority_scope" in expanded_names:
                    unresolved_keyword_expansion = True
                    continue
                keyword_names.update(expanded_names)
            row = _CallSite(
                module=module,
                source_path=source_path,
                line=node.lineno,
                column=node.col_offset + 1,
                enclosing=".".join(self.scope),
                target="",
                keyword_names=frozenset(keyword_names),
                has_unresolved_keyword_expansion=unresolved_keyword_expansion,
                authority_scope=next(
                    (
                        item.value.value
                        for item in node.keywords
                        if item.arg == "authority_scope"
                        and isinstance(item.value, ast.Constant)
                        and isinstance(item.value.value, str)
                    ),
                    None,
                ),
            )
            resolved = _attribute_name(node.func, bindings, active_shadows)
            recursive_aliases = sorted(
                {
                    item.id
                    for item in ast.walk(node.func)
                    if isinstance(item, ast.Name) and item.id in ambiguous_alias_names
                }
            )
            if recursive_aliases:
                ambiguous.append(
                    _node_diagnostic(
                        source_path,
                        node,
                        "recursive_attribute_alias_cycle:" + ",".join(recursive_aliases),
                    )
                )
            matched = resolved & _CONSTRUCTOR_TARGETS
            if matched:
                if len(matched) != 1:
                    ambiguous.append(
                        _node_diagnostic(source_path, node, "multiple_constructor_bindings")
                    )
                else:
                    constructors.append(
                        _CallSite(**{**row.__dict__, "target": next(iter(matched))})
                    )
            elif _PROMOTION_PORT_TARGET in resolved:
                promotion_calls.append(
                    _CallSite(**{**row.__dict__, "target": "self._promotion_port"})
                )
            else:
                rendered = ast.unparse(node.func)
                getattr_targets = _getattr_target(node, active_shadows)
                if getattr_targets:
                    fixed_probe = _fixed_controller_getattr(node, active_shadows)
                    reason = (
                        _structural_probe_reason(node, active_shadows)
                        if fixed_probe is not None
                        else None
                    )
                    if fixed_probe is not None and reason is not None:
                        target, member = fixed_probe
                        if structural_probes is None:
                            ambiguous.append(
                                _node_diagnostic(
                                    source_path,
                                    node,
                                    "structural_probe_output_unbound",
                                )
                            )
                        else:
                            structural_probes.append(
                                _StructuralCapabilityProbe(
                                    module=module,
                                    source_path=source_path,
                                    line=node.lineno,
                                    column=node.col_offset + 1,
                                    member=member,
                                    target=target,
                                    reason=reason,
                                )
                            )
                    else:
                        ambiguous.append(
                            _node_diagnostic(
                                source_path,
                                node,
                                "dynamic_target_resolution:" + ast.unparse(node),
                            )
                        )
                else:
                    inline_constructor = (
                        isinstance(node.func, ast.Attribute)
                        and isinstance(node.func.value, ast.Call)
                        and bool(
                            _attribute_name(
                                node.func.value.func,
                                bindings,
                                active_shadows,
                            )
                            & _CONSTRUCTOR_TARGETS
                        )
                    )
                    if (
                        any(name in rendered for name in _DYNAMIC_TARGET_MARKERS)
                        and not inline_constructor
                    ):
                        ambiguous.append(_node_diagnostic(source_path, node, rendered))
                    elif rendered in {
                        "getattr",
                        "globals",
                        "__import__",
                        "importlib.import_module",
                    }:
                        rendered_call = ast.unparse(node)
                        if any(name in rendered_call for name in _DYNAMIC_TARGET_MARKERS):
                            ambiguous.append(
                                _node_diagnostic(
                                    source_path,
                                    node,
                                    "dynamic_target_resolution:" + rendered_call,
                                )
                            )
            self.generic_visit(node)

    _Visitor().visit(tree)
    return tuple(constructors), tuple(promotion_calls), tuple(ambiguous)


def _production_python_paths(repo_root: Path) -> tuple[set[str], set[str]]:
    census = python_source_path_census(repo_root)
    return (
        {
            row
            for row in census.git_paths
            if classify_python_source_role(row) == "production_capable"
        },
        {
            row
            for row in census.filesystem_paths
            if classify_python_source_role(row) == "production_capable"
        },
    )


def _assert_constructor_contract(
    constructors: tuple[_CallSite, ...],
    promotion_calls: tuple[_CallSite, ...],
    ambiguous: tuple[str, ...],
) -> None:
    assert ambiguous == ()
    expected_production = {
        (
            "polisyos.runtime.http.services.control.generation_cycle",
            "src/polisyos/runtime/http/services/control/generation_cycle.py",
            "compile_and_run_recursive_generation_cycle",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset(
                {
                    "repo_root",
                    "cycle_substrate_context",
                    "eval_safety_verifier",
                    "candidate_cycle_verified_nl_job_scope",
                    "generic_cycle_simulation_handoff",
                    "fastlane_resolution_policy",
                    "generation_port",
                    "_producer_budget_reconciler",
                    "candidate_cycle_context_artifact_owner",
                    "artifact_store",
                    "catalog_serving_source",
                    "catalog_run_profile",
                    "model_id",
                    "generic_cycle_simulation_admission_owner",
                    "generic_cycle_simulation_currentness_resolver",
                    "promotion_runtime",
                    "physical_n5_budget_scope",
                }
            ),
        ),
        (
            "polisyos.runtime.http.services.control.generation_cycle",
            "src/polisyos/runtime/http/services/control/generation_cycle.py",
            "compile_and_run_recursive_generation_cycle",
            "polisyos.runtime.quality.recursive_generation_cycle."
            "build_default_recursive_generation_cycle_controller",
            frozenset(
                {
                    "repo_root",
                    "model_id",
                    "promotion_runtime",
                    "eval_safety_verifier",
                    "catalog_run_profile",
                    "measurement_root_execution_binding",
                    "catalog_serving_source",
                    "capability_resolver",
                    "fastlane_resolution_policy",
                    "native_derivation_planning_selector",
                }
            ),
        ),
        (
            "polisyos.runtime.http.services.model_input_successor_action",
            "src/polisyos/runtime/http/services/model_input_successor_action.py",
            "run_native_model_input_use_action",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset(
                {
                    "repo_root",
                    "_producer_budget_reconciler",
                    "cycle_substrate_context",
                    "catalog_serving_source",
                    "generic_cycle_simulation_admission_owner",
                    "generic_cycle_simulation_currentness_resolver",
                    "promotion_runtime",
                    "generic_cycle_simulation_handoff",
                }
            ),
        ),
        (
            "polisyos.runtime.quality.acquisition_evaluation_dispatch",
            "src/polisyos/runtime/quality/acquisition_evaluation_dispatch.py",
            "dispatch_candidate_experiment_reuse",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset(
                {
                    "capability_resolver",
                    "repo_root",
                    "candidate_simulation_currentness_resolver",
                    "cycle_substrate_context",
                    "artifact_store",
                    "catalog_serving_source",
                    "candidate_simulation_handoff",
                    "model_id",
                    "_prepared_n5_configuration",
                    "promotion_runtime",
                    "simulation_port",
                }
            ),
        ),
        (
            "polisyos.runtime.quality.acquisition_evaluation_dispatch",
            "src/polisyos/runtime/quality/acquisition_evaluation_dispatch.py",
            "dispatch_candidate_experiment_evaluation",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset(
                {
                    "capability_resolver",
                    "repo_root",
                    "candidate_simulation_currentness_resolver",
                    "cycle_substrate_context",
                    "artifact_store",
                    "catalog_serving_source",
                    "candidate_simulation_handoff",
                    "model_id",
                    "_prepared_n5_configuration",
                    "promotion_runtime",
                }
            ),
        ),
        (
            "polisyos.runtime.quality.acquisition_evaluation_dispatch",
            "src/polisyos/runtime/quality/acquisition_evaluation_dispatch.py",
            "_current_cheap_continuation",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset(
                {
                    "capability_resolver",
                    "repo_root",
                    "candidate_simulation_currentness_resolver",
                    "cycle_substrate_context",
                    "artifact_store",
                    "catalog_serving_source",
                    "candidate_simulation_handoff",
                    "model_id",
                    "_prepared_n5_configuration",
                    "promotion_runtime",
                }
            ),
        ),
        (
            "polisyos.runtime.quality.acquisition_evaluation_dispatch",
            "src/polisyos/runtime/quality/acquisition_evaluation_dispatch.py",
            "_dispatch_candidate_retained_continuation",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset(
                {
                    "capability_resolver",
                    "repo_root",
                    "candidate_simulation_currentness_resolver",
                    "cycle_substrate_context",
                    "artifact_store",
                    "catalog_serving_source",
                    "candidate_simulation_handoff",
                    "model_id",
                    "_prepared_n5_configuration",
                    "promotion_runtime",
                }
            ),
        ),
        (
            "polisyos.runtime.quality.acquisition_world_growth",
            "src/polisyos/runtime/quality/acquisition_world_growth.py",
            "AcquisitionWorldGrowthBridge.resume",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset(
                {
                    "repo_root",
                    "model_id",
                    "promotion_runtime",
                    "_producer_budget_reconciler",
                    "cycle_substrate_context",
                    "generic_cycle_simulation_admission_owner",
                    "generic_cycle_simulation_handoff",
                    "generic_cycle_simulation_currentness_resolver",
                    "_prepared_n5_configuration",
                    "candidate_simulation_handoff",
                    "candidate_simulation_currentness_resolver",
                    "simulation_port",
                }
            ),
        ),
        (
            "polisyos.runtime.quality.acquisition_world_growth",
            "src/polisyos/runtime/quality/acquisition_world_growth.py",
            "AcquisitionWorldGrowthBridge."
            "_prepare_candidate_source_reentry_with_evaluation",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset(
                {
                    "candidate_simulation_handoff",
                    "model_id",
                    "repo_root",
                    "_producer_budget_reconciler",
                    "promotion_runtime",
                    "candidate_simulation_currentness_resolver",
                    "cycle_substrate_context",
                    "simulation_port",
                    "_prepared_n5_configuration",
                }
            ),
        ),
        (
            "polisyos.runtime.quality.recursive_generation_cycle",
            "src/polisyos/runtime/quality/recursive_generation_cycle.py",
            "build_default_recursive_generation_cycle_controller",
            "polisyos.runtime.quality.recursive_generation_cycle."
            "RecursiveGenerationCycleController",
            frozenset(
                {
                    "repo_root",
                    "model_id",
                    "promotion_runtime",
                    "eval_safety_verifier",
                    "catalog_run_profile",
                    "measurement_root_execution_binding",
                    "catalog_serving_source",
                    "capability_resolver",
                    "fastlane_resolution_policy",
                    "native_derivation_planning_selector",
                }
            ),
        ),
        (
            "polisyos.runtime.quality.recursive_generation_cycle",
            "src/polisyos/runtime/quality/recursive_generation_cycle.py",
            "RecursiveGenerationCycleController.run.evaluate_node",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset(
                {
                    "repo_root",
                    "generic_cycle_simulation_child_selection",
                    "candidate_simulation_currentness_resolver",
                    "eval_safety_verifier",
                    "cycle_substrate_context",
                    "measurement_root_execution_binding",
                    "candidate_cycle_verified_nl_job_scope",
                    "generic_cycle_simulation_handoff",
                    "candidate_simulation_context_admission_owner",
                    "fastlane_resolution_policy",
                    "capability_resolver",
                    "generation_port",
                    "_producer_budget_reconciler",
                    "candidate_cycle_context_artifact_owner",
                    "artifact_store",
                    "catalog_serving_source",
                    "catalog_run_profile",
                    "candidate_simulation_handoff",
                    "model_id",
                    "generic_cycle_simulation_admission_owner",
                    "generic_cycle_simulation_currentness_resolver",
                    "generic_n4_child_profile_set_ref",
                    "native_derivation_planning_selector",
                    "promotion_runtime",
                    "value_port",
                    "physical_n5_budget_scope",
                }
            ),
        ),
        (
            "polisyos.runtime.quality.generation_cycle",
            "src/polisyos/runtime/quality/generation_cycle.py",
            "GenerationCycleController.__init__",
            "polisyos.runtime.quality.promotion_sequence.CanonicalN9PromotionPort",
            frozenset(
                {
                    "repo_root",
                    "promotion_runtime",
                    "epoch_n9_evidence_resolver",
                    "context_provider",
                    "measurement_catalog",
                    "measurement_providers",
                    "execution_scope_binding",
                }
            ),
        ),
    }
    observed_production = {
        (row.module, row.source_path, row.enclosing, row.target, row.keyword_names)
        for row in constructors
        if row.source_path.startswith("src/")
    }
    assert observed_production == expected_production
    assert all(
        row.authority_scope is None for row in constructors if row.source_path.startswith("src/")
    )

    expected_executable_documentation = {
        (
            "docs.superpowers.journals.gy-phase5-evidence.pr1.runtime_snapshot",
            "docs/superpowers/journals/gy-phase5-evidence/pr1/runtime_snapshot.py",
            "",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset({"repo_root"}),
        ),
        (
            "docs.superpowers.journals.gy-phase5-evidence.pr1.scope_audit",
            "docs/superpowers/journals/gy-phase5-evidence/pr1/scope_audit.py",
            "inventory",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset({"repo_root"}),
        ),
        (
            "docs.superpowers.journals.gy-phase5-evidence.shared.skg_real_replay",
            "docs/superpowers/journals/gy-phase5-evidence/shared/skg_real_replay.py",
            "main",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset({"repo_root"}),
        ),
    }
    expected_verification = {
        (
            "tools.quality.validation.check_layer3_gy_composition_artifacts",
            "tools/quality/validation/check_layer3_gy_composition_artifacts.py",
            "_build_lane0_depth_n_run._lane0_leaf_controller",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset(
                {
                    "artifact_store",
                    "authority_scope",
                    "generation_port",
                    "grounding_port",
                    "promotion_port",
                    "repo_root",
                    "simulation_port",
                    "value_port",
                }
            ),
            "contract_testing",
        ),
        (
            "tools.quality.validation.check_layer3_gy_composition_artifacts",
            "tools/quality/validation/check_layer3_gy_composition_artifacts.py",
            "_build_lane0_depth_n_run",
            "polisyos.runtime.quality.recursive_generation_cycle."
            "RecursiveGenerationCycleController.for_contract_testing",
            frozenset({"artifact_store", "cycle_controller_factory", "repo_root"}),
            None,
        ),
        (
            "tools.quality.validation.check_layer3_gy_composition_artifacts",
            "tools/quality/validation/check_layer3_gy_composition_artifacts.py",
            "_build_lane0_depth_n_run._lane0_leaf_controller",
            "polisyos.runtime.quality.promotion_sequence.CanonicalN9PromotionPort",
            frozenset({"repo_root"}),
            None,
        ),
        (
            "tools.quality.validation.check_layer3_gy_depth_n_universality_contract",
            "tools/quality/validation/check_layer3_gy_depth_n_universality_contract.py",
            "_governed_verification_recursive_controller.build_leaf_controller",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset(
                {
                    "authority_scope",
                    "cycle_substrate_context",
                    "generation_port",
                    "model_id",
                    "promotion_port",
                    "repo_root",
                }
            ),
            "contract_testing",
        ),
        (
            "tools.quality.validation.check_layer3_gy_depth_n_universality_contract",
            "tools/quality/validation/check_layer3_gy_depth_n_universality_contract.py",
            "_governed_verification_recursive_controller.build_leaf_controller",
            "polisyos.runtime.quality.promotion_sequence."
            "CanonicalN9PromotionPort._for_verification",
            frozenset({"confidence_ledger_session", "repo_root"}),
            None,
        ),
        (
            "tools.quality.validation.check_layer3_gy_depth_n_universality_contract",
            "tools/quality/validation/check_layer3_gy_depth_n_universality_contract.py",
            "_governed_verification_recursive_controller",
            "polisyos.runtime.quality.recursive_generation_cycle."
            "RecursiveGenerationCycleController.for_contract_testing",
            frozenset({"cycle_controller_factory", "repo_root"}),
            None,
        ),
        (
            "tools.quality.validation.check_layer3_gy_epoch_chronology_contract",
            "tools/quality/validation/check_layer3_gy_epoch_chronology_contract.py",
            "_run_generation_cycle",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset({"generation_port", "promotion_runtime", "repo_root"}),
            None,
        ),
        (
            "tools.quality.validation.check_layer3_gy_epoch_chronology_contract",
            "tools/quality/validation/check_layer3_gy_epoch_chronology_contract.py",
            "_n9_and_public_probe",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset({"generation_port", "promotion_runtime", "repo_root"}),
            None,
        ),
        (
            "tools.quality.validation.check_layer3_gy_generation_cycle_contract",
            "tools/quality/validation/check_layer3_gy_generation_cycle_contract.py",
            "_build_live_payload_in_verification_namespace",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset(
                {
                    "authority_scope",
                    "generated_at",
                    "generation_port",
                    "grounding_port",
                    "promotion_port",
                    "repo_root",
                    "value_port",
                }
            ),
            "contract_testing",
        ),
        (
            "tools.quality.validation.check_layer3_gy_generation_cycle_contract",
            "tools/quality/validation/check_layer3_gy_generation_cycle_contract.py",
            "_build_live_payload_in_verification_namespace",
            "polisyos.runtime.quality.promotion_sequence."
            "CanonicalN9PromotionPort._for_verification",
            frozenset({"confidence_ledger_session_factory", "repo_root"}),
            None,
        ),
        (
            "tools.quality.validation.check_layer3_gy_generation_cycle_disposition_ledger",
            "tools/quality/validation/check_layer3_gy_generation_cycle_disposition_ledger.py",
            "_n8_value_gate_evidence",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset({"authority_scope", "repo_root"}),
            "contract_testing",
        ),
        (
            "tools.quality.validation.check_layer3_gy_second_domain_pack",
            "tools/quality/validation/check_layer3_gy_second_domain_pack.py",
            "_build_cycle_trace.run",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset(
                {
                    "authority_scope",
                    "cycle_substrate_context",
                    "generation_port",
                    "promotion_port",
                    "repo_root",
                }
            ),
            "contract_testing",
        ),
        (
            "tools.quality.validation.check_layer3_gy_second_domain_pack",
            "tools/quality/validation/check_layer3_gy_second_domain_pack.py",
            "_build_cycle_trace.run",
            "polisyos.runtime.quality.promotion_sequence."
            "CanonicalN9PromotionPort._for_verification",
            frozenset({"confidence_ledger_session", "repo_root"}),
            None,
        ),
        (
            "tools.quality.validation.check_layer3_gy_value_gate_contract",
            "tools/quality/validation/check_layer3_gy_value_gate_contract.py",
            "_run_real_first_vertical_cycle",
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController",
            frozenset(
                {
                    "authority_scope",
                    "cycle_substrate_context",
                    "generation_port",
                    "promotion_port",
                    "repo_root",
                }
            ),
            "contract_testing",
        ),
    }
    observed_verification = {
        (
            row.module,
            row.source_path,
            row.enclosing,
            row.target,
            row.keyword_names,
            row.authority_scope,
        )
        for row in constructors
        if row.source_path.startswith("tools/")
    }
    assert observed_verification == expected_verification
    observed_executable_documentation = {
        (row.module, row.source_path, row.enclosing, row.target, row.keyword_names)
        for row in constructors
        if row.source_path.startswith("docs/")
    }
    assert observed_executable_documentation == expected_executable_documentation
    # The HTTP route has two branches that invoke the same default factory with
    # the same signature, so the production signature set contains one fewer
    # row than its source call-site count.
    expected_production_call_sites = len(expected_production) + 1
    assert len(constructors) == (
        expected_production_call_sites
        + len(expected_executable_documentation)
        + len(expected_verification)
    )
    assert not any(row.has_unresolved_keyword_expansion for row in constructors)
    assert all(
        row.authority_scope is None
        for row in constructors
        if row.source_path.startswith(("src/", "docs/"))
    )
    expected_promotion_calls = {
        (
            "polisyos.runtime.quality.generation_cycle",
            "src/polisyos/runtime/quality/generation_cycle.py",
            "GenerationCycleController._promote_completed_generation",
            frozenset({"admitted_batch", "problem", "deployment_identity"}),
        ),
        (
            "polisyos.runtime.quality.generation_cycle",
            "src/polisyos/runtime/quality/generation_cycle.py",
            "GenerationCycleController._promote_completed_generation",
            frozenset({"summaries", "problem"}),
        ),
        (
            "polisyos.runtime.quality.generation_cycle",
            "src/polisyos/runtime/quality/generation_cycle.py",
            "GenerationCycleController._promote_completed_generation",
            frozenset({"admitted_batch", "problem"}),
        ),
    }
    assert len(promotion_calls) == len(expected_promotion_calls)
    assert {
        (row.module, row.source_path, row.enclosing, row.keyword_names) for row in promotion_calls
    } == expected_promotion_calls
    assert not any(row.has_unresolved_keyword_expansion for row in promotion_calls)


def _assert_task_44_export_contract(
    *,
    expected_decision_names: tuple[str, ...],
    expected_owner_names: tuple[str, ...],
    decision_owner_names: set[str],
    decision_facade_names: set[str],
    decision_star_names: set[str],
    decision_direct_only_names: tuple[str, ...],
    expected_control_facade_names: tuple[str, ...],
    control_facade_names: set[str],
    control_star_names: set[str],
    control_direct_only_names: tuple[str, ...],
    control_owner_names: set[str],
    control_owner_attributes: set[str],
    scientist_names: set[str],
    scientist_lazy_names: set[str],
    scientist_service_names: tuple[str, ...],
    scientist_service_bindings: dict[str, tuple[str, str] | None],
    core_public_names: set[str],
    core_dir_names: set[str],
    core_lazy_imports: dict[str, str],
) -> None:
    expected_decision = set(expected_decision_names)
    assert len(expected_decision_names) == len(expected_decision)
    expected_owner = set(expected_owner_names)
    assert len(expected_owner) == len(expected_owner_names)
    assert decision_owner_names == expected_owner
    owner_only = expected_owner - expected_decision
    assert owner_only.isdisjoint(core_public_names)
    assert owner_only.isdisjoint(core_dir_names)
    assert owner_only.isdisjoint(core_lazy_imports)
    assert decision_facade_names == expected_decision
    decision_direct_only = set(decision_direct_only_names)
    assert decision_direct_only.issubset(expected_decision)
    assert decision_star_names == expected_decision - decision_direct_only

    expected_control_facade = set(expected_control_facade_names)
    assert len(expected_control_facade_names) == len(expected_control_facade)
    assert control_facade_names == expected_control_facade
    assert expected_control_facade.issubset(control_owner_attributes)
    control_direct_only = set(control_direct_only_names)
    assert control_direct_only.issubset(expected_control_facade)
    assert control_star_names == expected_control_facade - control_direct_only

    control_epoch_names = ("EpochValidityBatchRequest", "EpochValidityBatchResponse")
    assert (
        tuple(
            name for name in expected_control_facade_names if name.startswith("EpochValidityBatch")
        )
        == control_epoch_names
    )
    assert set(control_epoch_names).issubset(control_owner_names)
    assert set(control_epoch_names).issubset(control_facade_names)
    assert scientist_lazy_names == scientist_names
    assert scientist_service_names == ("DecisionValidityService",)
    assert set(scientist_service_names).issubset(scientist_names)
    assert scientist_service_bindings == {
        "DecisionValidityService": (
            "polisyos.scientist.validation.decision_validity",
            "DecisionValidityService",
        )
    }

    for name in expected_decision:
        assert name in core_dir_names
        assert core_lazy_imports.get(name) == "polisyos.core.contracts.decision_validity"
    for name in expected_control_facade:
        assert name in core_dir_names
        assert core_lazy_imports.get(name) == "polisyos.core.contracts.control"
    assert decision_star_names.issubset(core_public_names)
    assert control_star_names.issubset(core_public_names)

    forbidden = {
        "_DecisionValidityStateStore",
        "DecisionValidityStateStore",
        "EpochValidityPredicateClass",
        "UnconfiguredEpochTransitionVerifier",
        "ArtifactEpochValidityAuthorityGate",
        "ArtifactEpochValidityN9EvidenceResolver",
        "ArtifactEpochValidityPreN9SubjectAuthority",
        "seal_pre_n9_admitted_candidate_batch",
    }
    assert forbidden.isdisjoint(decision_owner_names)
    assert forbidden.isdisjoint(control_owner_names)
    assert forbidden.isdisjoint(scientist_names)
    assert forbidden.isdisjoint(core_lazy_imports)


def test_default_recursive_generation_factory_binds_subject_authority_and_gate(
    tmp_path: Path,
) -> None:
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    controller = build_default_recursive_generation_cycle_controller(
        repo_root=tmp_path,
        promotion_runtime=runtime,
    )

    assert controller._promotion_runtime is runtime
    assert controller._epoch_subject_authority is runtime.epoch_subject_authority
    assert controller._epoch_validity_gate is runtime.epoch_validity_gate
    assert controller._epoch_n9_evidence_resolver is runtime.epoch_n9_evidence_resolver


def test_direct_recursive_controller_rejects_foreign_epoch_dependencies(tmp_path: Path) -> None:
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "owner-cas"))
    foreign = PromotionRuntime(store=FileSystemCAS(tmp_path / "foreign-cas"))

    with pytest.raises(ValueError, match="recursive_epoch_dependencies_must_be_runtime_derived"):
        RecursiveGenerationCycleController(
            promotion_runtime=runtime,
            epoch_validity_gate=foreign.epoch_validity_gate,
        )


@pytest.mark.asyncio
async def test_production_recursive_owner_requires_explicit_eval_safety_context_mapping(
    tmp_path: Path,
) -> None:
    from tests.unit.runtime.quality.test_generation_cycle import _budget, _problem

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem = _problem(f"recursive_missing_eval_safety_context_{uuid4().hex}")
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
    )
    controller = build_default_recursive_generation_cycle_controller(
        promotion_runtime=runtime,
    )

    with pytest.raises(
        RecursiveGenerationCycleError,
        match="recursive_eval_safety_context_not_established",
    ):
        await controller.run(
            graph,
            problems_by_node={root_ref: problem},
            budget_state=_budget(),
            recursive_budget=RecursiveCycleBudget(
                max_depth=0,
                max_nodes=1,
                min_cycles_per_leaf=1,
                max_cycles_per_leaf=1,
            ),
        )


@pytest.mark.asyncio
async def test_non_simulation_leaf_requires_current_eval_safety_head(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.runtime.http.services.control import evaluation_safety as c02
    from polisyos.runtime.quality import evaluation_safety as es
    from polisyos.runtime.quality import generation_cycle as generation_cycle_owner
    from polisyos.runtime.quality import recursive_generation_cycle as recursive_cycle_owner
    from polisyos.runtime.quality.generation_cycle import (
        JointSimulationPort,
        RealValueOwnerGateway,
        ValueOwnerAccessError,
        currentness_for_generation_cycle_run,
        validate_generation_cycle_candidate_run,
        validate_generation_cycle_run,
    )
    from tests.unit.runtime.http.services import test_evaluation_safety as c02_test
    from tests.unit.runtime.quality.test_generation_cycle import (
        REPO_ROOT,
        _Atom,
        _budget,
        _Candidate,
        _CgfGenerationPort,
        _problem,
    )
    from tests.unit.runtime.quality.test_value_gate import (
        _non_simulation_execution_context,
        _simulation,
        _world_record,
    )

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "promotion-cas"))
    problem = _problem(f"recursive_eval_safety_{uuid4().hex}")
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
    )
    recursive_budget = RecursiveCycleBudget(
        max_depth=0,
        max_nodes=1,
        min_cycles_per_leaf=1,
        max_cycles_per_leaf=1,
    )
    candidate = _Candidate(
        candidate_id="candidate_cgf_shadow",
        atom=_Atom(
            "candidate_cgf_shadow",
            "sha256:" + "4" * 64,
            target_world_slots=("firm_survival",),
        ),
        diversity_key=("grant", "firms", "cgf_shadow", "baseline"),
    )
    world = _world_record("7")
    simulation = _simulation(world, candidate_id=candidate.candidate_id)
    bound_context = _non_simulation_execution_context(
        mode="field_pilot",
        candidate=candidate,
        world=world,
        problem=problem,
    )
    original_intake = c02_test.EvaluationAttemptIntake

    def bound_intake(**values: object) -> es.EvaluationAttemptIntake:
        values.update(
            {
                "candidate_ref": bound_context.candidate_ref,
                "world_model_record_ref": bound_context.world_model_record_ref,
            }
        )
        return original_intake(**values)

    monkeypatch.setattr(c02_test, "EvaluationAttemptIntake", bound_intake)
    fixture = c02_test._passing_fixture(  # noqa: SLF001
        tmp_path / "eval-safety",
        design_problem_ref=problem_ref,
    )

    def actual_n5_input_ref(
        observation: object,
        *,
        artifact_store: ArtifactStore | None = None,
    ) -> object:
        assert observation is simulation
        assert artifact_store is runtime.store
        return fixture.execution_context.evaluation_input_refs[0]

    monkeypatch.setattr(
        generation_cycle_owner,
        "simulation_evaluation_input_ref",
        actual_n5_input_ref,
    )

    class CurrentStateResolver:
        def resolve(
            self,
            context: es.EvaluationExecutionContext,
        ) -> c02.EvaluationSafetyReplayMaterial:
            del context
            return fixture.replay_material

    concrete_verifier = c02.EvaluationSafetyAdmissionVerifier(
        persistence_service=fixture.service,
        current_state_resolver=CurrentStateResolver(),
        authority_resolver=fixture.authority_resolver,
        appointment_resolver=fixture.appointment_resolver,
        verifier_registry=fixture.verifier_registry,
    )

    class ReplayFirstPositive:
        def __init__(self) -> None:
            self.first: es.EvalSafetyConsumerAdmissionReceipt | None = None

        def require_admission(
            self,
            context: es.EvaluationExecutionContext,
            challenge: es.EvalSafetyAdmissionChallenge,
        ) -> es.EvalSafetyConsumerAdmissionReceipt:
            if self.first is None:
                self.first = concrete_verifier.require_admission(context, challenge)
            return self.first

    owner_calls: list[str] = []
    n4_calls = 0
    n5_calls = 0

    def actual_n5(
        self: JointSimulationPort,
        *,
        candidate: object,
        problem: object,
        cycle_index: int,
    ) -> object:
        nonlocal n5_calls
        del self, problem, cycle_index
        n5_calls += 1
        assert candidate.candidate_id == simulation.candidate_id  # type: ignore[attr-defined]
        return simulation

    def value_owner_spy(
        self: RealValueOwnerGateway,
        **values: object,
    ) -> object:
        del self, values
        owner_calls.append("load_value_data_profile")
        raise ValueOwnerAccessError("value_owner_data_profile_invalid")

    monkeypatch.setattr(JointSimulationPort, "__call__", actual_n5)
    monkeypatch.setattr(RealValueOwnerGateway, "load_value_data_profile", value_owner_spy)

    class _CanonicalFixtureN4Port(N4GenerationPort):
        def __init__(self) -> None:
            super().__init__(model_id="fixture-model")
            self._delegate = _CgfGenerationPort()

        async def __call__(self, problem, *, cycle_index):
            nonlocal n4_calls
            n4_calls += 1
            return await self._delegate(problem, cycle_index=cycle_index)

    async def run_leaf(
        *,
        context: es.EvaluationExecutionContext,
        verifier: object,
        context_bindings: dict[str, es.EvaluationExecutionContext] | None = None,
    ):
        controller = build_default_recursive_generation_cycle_controller(
            repo_root=REPO_ROOT,
            promotion_runtime=runtime,
            eval_safety_verifier=verifier,
        )
        return await controller.run(
            graph,
            problems_by_node={root_ref: problem},
            budget_state=_budget(),
            recursive_budget=recursive_budget,
            n4_generation_ports_by_node={root_ref: _CanonicalFixtureN4Port()},
            evaluation_contexts_by_node=(
                {root_ref: context} if context_bindings is None else context_bindings
            ),
            execution_intents_by_node={root_ref: "field_pilot"},
        )

    current = await run_leaf(
        context=fixture.execution_context,
        verifier=concrete_verifier,
    )
    replaying_verifier = ReplayFirstPositive()
    replayed = await run_leaf(
        context=fixture.execution_context,
        verifier=replaying_verifier,
    )
    current_leaf = current.leaf_nodes[0]
    assert current_leaf.cycle_run is not None
    current_run = current_leaf.cycle_run
    currentness = currentness_for_generation_cycle_run(current_run)
    assert currentness.status == "not_established"
    assert currentness.census_verdict == "UNRUN"
    assert current_run.strangle_receipt.status == "not_established"
    assert "n6_census_issuer_not_appointed" in current_run.strangle_receipt.limitation_refs
    assert validate_generation_cycle_candidate_run(current_run) == ()
    strict_issue_codes = {issue["code"] for issue in validate_generation_cycle_run(current_run)}
    assert "strangle_receipt_currentness_not_established" in strict_issue_codes
    assert "single_pass_fixture_survives_as_production_cycle" not in strict_issue_codes
    assert current_run.promotion_port.status == "not_promoted"
    assert current_run.promotion_port.receipts == ()
    assert current_run.promotion_port.reason == (
        "generation_cycle_blocked_before_n9:voi_safety_cap_reached_without_scheduler_stop"
    )
    assert (
        current_run.deployment_identity_status
        == currentness.loaded_identity_status
        == "established"
    )
    assert currentness.census_verdict == "UNRUN"
    assert currentness.reason_code == "n6_census_issuer_not_appointed"
    assert current_run.deployment_identity == currentness.loaded_deployment_identity
    assert (
        current_run.deployment_identity_reason
        == currentness.loaded_identity_reason_code
        is None
    )
    stale_context = fixture.execution_context.model_copy(
        update={
            "eval_safety_revision_head_ref": c02_test._ref(  # noqa: SLF001
                "sha256:" + "f" * 64,
                "test.certificate-revision",
            )
        }
    )
    n4_n5_calls_before_stale = (n4_calls, n5_calls)
    with pytest.raises(
        RecursiveGenerationCycleError,
        match="recursive_eval_safety_context_not_current",
    ):
        await run_leaf(context=stale_context, verifier=concrete_verifier)
    assert (n4_calls, n5_calls) == n4_n5_calls_before_stale

    foreign_problem = _problem(f"recursive_eval_safety_foreign_{uuid4().hex}")
    foreign_context = fixture.execution_context.model_copy(
        update={"design_problem_ref": gy_content_hash(foreign_problem.model_dump(mode="json"))}
    )

    class VerifierMustNotRun:
        def require_admission(
            self,
            context: es.EvaluationExecutionContext,
            challenge: es.EvalSafetyAdmissionChallenge,
        ) -> es.EvalSafetyConsumerAdmissionReceipt:
            del context, challenge
            raise AssertionError("foreign problem context reached EvalSafety verifier")

    owner_calls_before_foreign = tuple(owner_calls)
    with pytest.raises(
        RecursiveGenerationCycleError,
        match="recursive_eval_safety_design_problem_mismatch",
    ):
        await run_leaf(
            context=foreign_context,
            verifier=VerifierMustNotRun(),
            context_bindings={root_ref: foreign_context},
        )
    assert tuple(owner_calls) == owner_calls_before_foreign

    def value_observation(run):
        leaf = run.leaf_nodes[0]
        assert leaf.cycle_run is not None
        return leaf.cycle_run.value_port

    current_value = value_observation(current)
    replayed_value = value_observation(replayed)
    assert replaying_verifier.first is not None
    assert replaying_verifier.first.status == "verified"
    assert replaying_verifier.first.certificate_ref == (
        fixture.execution_context.eval_safety_certificate_ref
    )
    assert replaying_verifier.first.current_revision_head_ref == (
        fixture.execution_context.eval_safety_revision_head_ref
    )
    assert current_value.authority_blockers == ("value_owner_data_profile_invalid",)
    assert replayed_value.authority_blockers == ("eval_safety_consumer_admission_blocked",)
    assert owner_calls == ["load_value_data_profile"]
    n4_calls_before_invalid_bindings = n4_calls
    for invalid_bindings in (
        {},
        {root_ref: fixture.execution_context, "design-problem://extra": fixture.execution_context},
        {"design-problem://cross-leaf": fixture.execution_context},
    ):
        n4_calls_before_case = n4_calls
        with pytest.raises(
            RecursiveGenerationCycleError,
            match="recursive_eval_safety_context_denominator_mismatch",
        ):
            await run_leaf(
                context=fixture.execution_context,
                verifier=concrete_verifier,
                context_bindings=invalid_bindings,
            )
        assert n4_calls == n4_calls_before_case
    assert n4_calls == n4_calls_before_invalid_bindings

    # Removal probe: keep the same typed run markers but remove candidate-band
    # treatment at the recursive owner boundary. The strict currentness gate
    # must make this otherwise valid owner leaf unavailable to the caller.
    monkeypatch.setattr(
        recursive_cycle_owner,
        "validate_generation_cycle_candidate_run",
        generation_cycle_owner.validate_generation_cycle_run,
    )
    with pytest.raises(
        RecursiveGenerationCycleError,
        match="recursive_leaf_generation_cycle_invalid",
    ):
        await run_leaf(
            context=fixture.execution_context,
            verifier=concrete_verifier,
        )


@pytest.mark.asyncio
async def test_http_contextless_explicit_n4_refuses_before_n4(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retired Appendix-A selector:
    ``test_http_and_direct_recursive_paths_share_the_pre_n9_subject_strangle``.

    This HTTP-only fixture tests refusal before N4; it cannot establish HTTP/direct
    parity or owner-bound N4→N5→S8. A caller-supplied ``simulate_only`` string does not
    substitute for the missing served context. The direct-controller candidate path
    remains a separate residual and is not covered by this test.
    """

    from polisyos.runtime.quality.design_problem import DesignProblemAuthorityError
    from tests.unit.runtime.quality.test_generation_cycle import REPO_ROOT, _budget, _problem

    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))
    problem = _problem(f"recursive_owner_strangle_{uuid4().hex}")

    class _NeverCalledN4Port(N4GenerationPort):
        def __init__(self) -> None:
            super().__init__(model_id="fixture-model")
            self.calls = 0

        async def __call__(self, *_args, **_kwargs):
            self.calls += 1
            raise AssertionError("contextless explicit N4 was invoked")

    async def compile_problem(**kwargs):
        del kwargs
        return problem

    monkeypatch.setattr(
        generation_cycle_service,
        "build_design_problem_from_nl_request",
        compile_problem,
    )
    n4_port = _NeverCalledN4Port()
    with pytest.raises(DesignProblemAuthorityError) as exc_info:
        await generation_cycle_service.compile_and_run_recursive_generation_cycle(
            raw_request=problem.nl_provenance.raw_request,
            context={},
            model_name="fixture-model",
            execution_intent="simulate_only",
            compiler_gateway=object(),  # type: ignore[arg-type]
            budget_state=_budget(),
            recursive_budget=RecursiveCycleBudget(
                max_depth=0,
                max_nodes=1,
                min_cycles_per_leaf=1,
                max_cycles_per_leaf=1,
            ),
            root_evaluation_context=None,
            eval_safety_verifier=object(),  # type: ignore[arg-type]
            root_n4_generation_port=n4_port,
            promotion_runtime=runtime,
            repo_root=REPO_ROOT,
        )

    assert exc_info.value.code == "cycle_substrate_context_not_established"
    assert n4_port.calls == 0
    assert not tuple(
        artifact_id
        for artifact_id in runtime.store.iter_artifact_ids()
        if runtime.store.get_manifest(artifact_id).kind
        == "runtime.promotion.pre_n9_epoch_validity_subject"
    )


@pytest.mark.asyncio
async def test_http_recursive_route_carries_one_cycle_context_without_manual_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP → recursion → N6 must retain one content-bound substrate envelope."""

    from polisyos.runtime.quality.design_problem import DesignProblemAuthorityError
    from tests.unit.runtime.quality.test_generation_cycle import (
        REPO_ROOT,
        _budget,
        _cyc01_owner_bound_n5_case,
        _GenerationResult,
        _Ranking,
    )

    problem, substrate_context, candidate = _cyc01_owner_bound_n5_case()
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))

    class _NeverCalledVerifier:
        def require_admission(self, *_args, **_kwargs):
            raise AssertionError("ordinary HTTP test unexpectedly called EvalSafety verifier")

    async def compile_problem(**kwargs):
        del kwargs
        return problem

    monkeypatch.setattr(
        generation_cycle_service,
        "build_design_problem_from_nl_request",
        compile_problem,
    )

    def source_scan_must_not_run(*_args, **_kwargs):
        pytest.fail("served_candidate_reentry_scanned_source_tree")

    monkeypatch.setattr(StrangleReceipt, "recompute", source_scan_must_not_run)

    class _ContextFixtureN4Port(N4GenerationPort):
        def __init__(self) -> None:
            super().__init__(model_id="fixture-model")
            self.calls = 0

        async def __call__(self, problem, *, cycle_index):
            del problem, cycle_index
            self.calls += 1
            return _GenerationResult(
                status="generated",
                candidates=(candidate,),
                surrogate_rankings=(
                    _Ranking(
                        candidate_id=candidate.candidate_id,
                        score=0.91,
                        voi_estimate=0.1,
                    ),
                ),
                grounding_dispositions=(),
            )

    recursive_budget = RecursiveCycleBudget(
        max_depth=0,
        max_nodes=1,
        min_cycles_per_leaf=1,
        max_cycles_per_leaf=1,
    )
    n4_port = _ContextFixtureN4Port()
    compiled = await generation_cycle_service.compile_and_run_recursive_generation_cycle(
        raw_request=problem.nl_provenance.raw_request,
        context={},
        model_name="fixture-model",
        execution_intent="simulate_only",
        compiler_gateway=object(),  # type: ignore[arg-type]
        budget_state=_budget(),
        recursive_budget=recursive_budget,
        root_evaluation_context=None,
        eval_safety_verifier=_NeverCalledVerifier(),
        cycle_substrate_context=substrate_context,
        root_n4_generation_port=n4_port,
        promotion_runtime=runtime,
        repo_root=REPO_ROOT,
    )

    assert compiled.recursive_run.leaf_nodes[0].cycle_run is not None
    leaf_cycle = compiled.recursive_run.leaf_nodes[0].cycle_run
    assert leaf_cycle.cycles
    simulation = leaf_cycle.cycles[0].simulation
    assert leaf_cycle.strangle_receipt.status == "not_established"
    assert leaf_cycle.promotion_port.status == "not_promoted"
    assert leaf_cycle.promotion_port.reason == (
        "generation_cycle_n6_census_not_established:n6_census_issuer_not_appointed"
    )
    assert simulation.status == "simulation_blocked"
    assert simulation.authority_blockers == ("joint_simulation_ncm_spec_missing",)
    assert simulation.world_model_record is substrate_context.world_model_record
    assert simulation.world_model_record.content_hash == (
        substrate_context.world_model_record_content_hash
    )
    assert n4_port.calls == 1

    assert compiled.cycle_substrate_context_ref == substrate_context.content_hash
    assert compiled.recursive_run.root_design_problem_ref == substrate_context.design_problem_ref
    leaf = compiled.recursive_run.leaf_nodes[0]
    assert leaf.cycle_run is not None
    assert leaf.cycle_run.cycles
    leaf_simulation = leaf.cycle_run.cycles[0].simulation
    assert leaf_simulation.world_model_record is substrate_context.world_model_record
    assert leaf_simulation.world_model_record.content_hash == (
        substrate_context.world_model_record_content_hash
    )
    assert leaf_simulation.world_model_record.world_model_record_id == (
        substrate_context.world_model_record.world_model_record_id
    )
    assert leaf_simulation.k_world_ref_before == substrate_context.world_model_record_content_hash
    assert leaf_simulation.k_world_ref_after == substrate_context.world_model_record_content_hash
    assert leaf_simulation.diagnostics["world_model_record_id"] == (
        substrate_context.world_model_record.world_model_record_id
    )
    assert leaf_simulation.diagnostics["world_model_record_content_hash"] == (
        substrate_context.world_model_record_content_hash
    )

    foreign_problem = problem.model_copy(
        update={"design_problem_id": "foreign_http_recursive_problem"}
    )

    async def compile_foreign(**kwargs):
        del kwargs
        return foreign_problem

    monkeypatch.setattr(
        generation_cycle_service,
        "build_design_problem_from_nl_request",
        compile_foreign,
    )
    with pytest.raises(DesignProblemAuthorityError) as exc_info:
        await generation_cycle_service.compile_and_run_recursive_generation_cycle(
            raw_request=foreign_problem.nl_provenance.raw_request,
            context={},
            model_name="fixture-model",
            compiler_gateway=object(),  # type: ignore[arg-type]
            budget_state=_budget(),
            recursive_budget=recursive_budget,
            root_evaluation_context=None,
            eval_safety_verifier=_NeverCalledVerifier(),
            cycle_substrate_context=substrate_context,
            root_n4_generation_port=_ContextFixtureN4Port(),
            promotion_runtime=runtime,
            repo_root=REPO_ROOT,
        )
    assert getattr(exc_info.value, "code", None) == "cycle_substrate_design_problem_mismatch"


@pytest.mark.asyncio
async def test_http_recursive_route_carries_one_context_to_n5_owner_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP → leaf → N5 must retain the one owner WMR on a typed NCM block."""

    from tests.unit.runtime.quality.test_generation_cycle import (
        REPO_ROOT,
        _budget,
        _cyc01_owner_bound_n5_case,
        _GenerationResult,
        _GroundingDisposition,
        _Ranking,
    )

    problem, substrate_context, candidate = _cyc01_owner_bound_n5_case()
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))

    class _NeverCalledVerifier:
        def require_admission(self, *_args, **_kwargs):
            raise AssertionError("owner-blocked N5 path unexpectedly called EvalSafety verifier")

    class _BoundN4Port(N4GenerationPort):
        def __init__(self) -> None:
            super().__init__(model_id="fixture-model")
            self.calls = 0

        async def __call__(self, problem, *, cycle_index):
            del problem, cycle_index
            self.calls += 1
            return _GenerationResult(
                status="generated",
                candidates=(candidate,),
                surrogate_rankings=(
                    _Ranking(
                        candidate_id=candidate.candidate_id,
                        score=0.91,
                        voi_estimate=0.1,
                    ),
                ),
                grounding_dispositions=(
                    _GroundingDisposition(
                        proposal_id=candidate.candidate_id,
                        candidate_id=candidate.candidate_id,
                        raw_candidate_hash=candidate.atom.content_hash,
                        disposition="shadow_bound",
                        selected_relation="exact",
                        shadow_atom_content_hash=candidate.atom.content_hash,
                    ),
                ),
            )

    async def compile_problem(**kwargs):
        del kwargs
        return problem

    monkeypatch.setattr(
        generation_cycle_service,
        "build_design_problem_from_nl_request",
        compile_problem,
    )
    n4_port = _BoundN4Port()
    compiled = await generation_cycle_service.compile_and_run_recursive_generation_cycle(
        raw_request=problem.nl_provenance.raw_request,
        context={},
        model_name="fixture-model",
        execution_intent="simulate_only",
        compiler_gateway=object(),  # type: ignore[arg-type]
        budget_state=_budget(),
        recursive_budget=RecursiveCycleBudget(
            max_depth=0,
            max_nodes=1,
            min_cycles_per_leaf=1,
            max_cycles_per_leaf=1,
        ),
        root_evaluation_context=None,
        eval_safety_verifier=_NeverCalledVerifier(),
        cycle_substrate_context=substrate_context,
        root_n4_generation_port=n4_port,
        promotion_runtime=runtime,
        repo_root=REPO_ROOT,
    )

    assert n4_port.calls == 1
    assert compiled.cycle_substrate_context_ref == substrate_context.content_hash
    leaf = compiled.recursive_run.leaf_nodes[0]
    assert leaf.cycle_run is not None
    assert leaf.cycle_run.cycles
    assert leaf.cycle_run.cycles[0].value_port.evaluation_mode == "simulate_only"
    assert leaf.cycle_run.promotion_port.status != "promoted"
    simulation = leaf.cycle_run.cycles[0].simulation
    assert simulation.status == "simulation_blocked"
    assert simulation.authority_blockers == ("joint_simulation_ncm_spec_missing",)
    assert simulation.world_model_record is substrate_context.world_model_record
    assert simulation.diagnostics["world_model_record_id"] == (
        substrate_context.world_model_record.world_model_record_id
    )
    assert simulation.diagnostics["world_model_record_content_hash"] == (
        substrate_context.world_model_record.content_hash
    )
    assert simulation.k_world_ref_before == substrate_context.world_model_record.content_hash
    assert simulation.k_world_ref_after == substrate_context.world_model_record.content_hash
    assert simulation.simulation_ref is None


@pytest.mark.asyncio
async def test_http_recursive_route_without_owner_context_fails_closed_before_boundary_wmr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Owner-context absence must not become an empty-map limited WMR route."""

    from polisyos.runtime.quality.design_problem import DesignProblemAuthorityError
    from tests.unit.runtime.quality.test_generation_cycle import (
        REPO_ROOT,
        _budget,
        _cyc01_owner_bound_n5_case,
        _GenerationResult,
        _GroundingDisposition,
        _Ranking,
    )

    problem, _substrate_context, candidate = _cyc01_owner_bound_n5_case()
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))

    class _NeverCalledVerifier:
        def require_admission(self, *_args, **_kwargs):
            raise AssertionError("owner-context absence reached EvalSafety verifier")

    class _BoundN4Port(N4GenerationPort):
        def __init__(self) -> None:
            super().__init__(model_id="fixture-model")
            self.calls = 0

        async def __call__(self, problem, *, cycle_index):
            del problem, cycle_index
            self.calls += 1
            return _GenerationResult(
                status="generated",
                candidates=(candidate,),
                surrogate_rankings=(
                    _Ranking(
                        candidate_id=candidate.candidate_id,
                        score=0.91,
                        voi_estimate=0.1,
                    ),
                ),
                grounding_dispositions=(
                    _GroundingDisposition(
                        proposal_id=candidate.candidate_id,
                        candidate_id=candidate.candidate_id,
                        raw_candidate_hash=candidate.atom.content_hash,
                        disposition="shadow_bound",
                        selected_relation="exact",
                        shadow_atom_content_hash=candidate.atom.content_hash,
                    ),
                ),
            )

    async def compile_problem(**kwargs):
        del kwargs
        return problem

    monkeypatch.setattr(
        generation_cycle_service,
        "build_design_problem_from_nl_request",
        compile_problem,
    )
    n4_port = _BoundN4Port()

    with pytest.raises(DesignProblemAuthorityError) as exc_info:
        await generation_cycle_service.compile_and_run_recursive_generation_cycle(
            raw_request=problem.nl_provenance.raw_request,
            context={},
            model_name="fixture-model",
            compiler_gateway=object(),  # type: ignore[arg-type]
            budget_state=_budget(),
            recursive_budget=RecursiveCycleBudget(
                max_depth=0,
                max_nodes=1,
                min_cycles_per_leaf=1,
                max_cycles_per_leaf=1,
            ),
            root_evaluation_context=None,
            eval_safety_verifier=_NeverCalledVerifier(),
            root_n4_generation_port=n4_port,
            promotion_runtime=runtime,
            repo_root=REPO_ROOT,
        )

    assert exc_info.value.code == "cycle_substrate_context_not_established"
    assert n4_port.calls == 0


@pytest.mark.asyncio
async def test_http_protected_explicit_n4_without_owner_context_fails_closed_before_boundary_wmr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Protected explicit N4 stays refused when its owner context is missing."""

    from polisyos.runtime.quality import design_generation as design_generation_owner
    from polisyos.runtime.quality.design_problem import DesignProblemAuthorityError
    from tests.unit.runtime.quality.test_generation_cycle import (
        REPO_ROOT,
        _budget,
        _cyc01_owner_bound_n5_case,
    )
    from tests.unit.runtime.quality.test_value_gate import (
        _non_simulation_execution_context,
    )

    problem, substrate_context, candidate = _cyc01_owner_bound_n5_case()
    evaluation_context = _non_simulation_execution_context(
        mode="field_pilot",
        candidate=candidate,
        world=substrate_context.world_model_record,
        problem=problem,
    )
    runtime = PromotionRuntime(store=FileSystemCAS(tmp_path / "cas"))

    class _NeverCalledVerifier:
        def require_admission(self, *_args, **_kwargs):
            raise AssertionError("owner-context absence reached EvalSafety verifier")

    class _ExplicitN4Port(N4GenerationPort):
        def __init__(self) -> None:
            super().__init__(model_id="fixture-model")
            self.calls = 0

        async def __call__(self, *_args, **_kwargs):
            self.calls += 1
            raise AssertionError("protected explicit N4 ran without substrate")

    async def compile_problem(**_kwargs):
        return problem

    monkeypatch.setattr(
        generation_cycle_service,
        "build_design_problem_from_nl_request",
        compile_problem,
    )

    def reject_candidate_proposal(**_kwargs):
        pytest.fail("protected explicit N4 route entered candidate-only proposal path")

    monkeypatch.setattr(
        design_generation_owner,
        "generate_design_candidate_proposal_under_a",
        reject_candidate_proposal,
    )
    n4_port = _ExplicitN4Port()

    with pytest.raises(DesignProblemAuthorityError) as exc_info:
        await generation_cycle_service.compile_and_run_recursive_generation_cycle(
            raw_request=problem.nl_provenance.raw_request,
            context={},
            model_name="fixture-model",
            execution_intent="field_pilot",
            compiler_gateway=object(),  # type: ignore[arg-type]
            budget_state=_budget(),
            recursive_budget=RecursiveCycleBudget(
                max_depth=0,
                max_nodes=1,
                min_cycles_per_leaf=1,
                max_cycles_per_leaf=1,
            ),
            root_evaluation_context=evaluation_context,
            eval_safety_verifier=_NeverCalledVerifier(),
            root_n4_generation_port=n4_port,
            promotion_runtime=runtime,
            repo_root=REPO_ROOT,
        )

    assert exc_info.value.code == "cycle_substrate_context_not_established"
    assert n4_port.calls == 0


@pytest.mark.asyncio
async def test_recursive_leaf_preserves_history_and_current_problem_binding() -> None:
    """A leaf retains prior cycles while its current binding follows the leaf head."""

    from polisyos.runtime.quality.generation_cycle import (
        GenerationCycleController,
        PendingN8ValuePort,
    )
    from tests.unit.runtime.quality.test_generation_cycle import (
        _AlwaysLowGrounding,
        _budget,
        _CounterexampleAwareGenerator,
        _problem,
    )

    problem = _problem("recursive_leaf_history_current")
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
    )
    generator = _CounterexampleAwareGenerator()

    def leaf_controller(_node_ref: str, _problem: object) -> GenerationCycleController:
        return GenerationCycleController(
            generation_port=generator,
            grounding_port=_AlwaysLowGrounding(),
            value_port=PendingN8ValuePort(),
        )

    controller = RecursiveGenerationCycleController.for_contract_testing(
        cycle_controller_factory=leaf_controller,
        repo_root=Path(__file__).resolve().parents[4],
    )
    run = await controller.run(
        graph,
        problems_by_node={root_ref: problem},
        budget_state=_budget(),
        recursive_budget=RecursiveCycleBudget(
            max_depth=0,
            max_nodes=1,
            min_cycles_per_leaf=2,
            max_cycles_per_leaf=2,
        ),
    )

    leaf = run.leaf_nodes[0]
    assert leaf.cycle_run is not None
    assert len(leaf.cycle_run.cycles) == 2
    assert leaf.cycle_run.design_problem_ref == leaf.design_problem_ref
    assert leaf.cycle_run.cycles[0].design_problem_ref == leaf.design_problem_ref
    assert leaf.cycle_run.cycles[-1].design_problem_ref == leaf.design_problem_ref


def test_product_relative_git_path_keeps_root_and_rejects_siblings() -> None:
    source_path = normalize_product_git_path("policy-engine/src/example.py", "policy-engine")
    root_module = normalize_product_git_path("policy-engine/package.py", "policy-engine")
    tests_path = normalize_product_git_path(
        "policy-engine/tests/unit/test_module.py", "policy-engine"
    )
    research_path = normalize_product_git_path(
        "policy-engine/docs/research/probe.py", "policy-engine"
    )
    assert source_path == "src/example.py"
    assert root_module == "package.py"
    assert tests_path == "tests/unit/test_module.py"
    assert research_path == "docs/research/probe.py"
    assert classify_python_source_role(source_path) == "production_capable"
    assert classify_python_source_role(root_module) == "production_capable"
    assert classify_python_source_role(tests_path) == "test_only"
    assert classify_python_source_role(research_path) == "research_only"
    # The Git-root prefix is removed exactly once before family classification;
    # raw or double-prefixed nested roots do not acquire a role by their suffix.
    double_prefixed_source = normalize_product_git_path(
        "policy-engine/policy-engine/src/module.py", "policy-engine"
    )
    assert double_prefixed_source is not None
    assert double_prefixed_source == "policy-engine/src/module.py"
    assert normalize_product_git_path("policy-engine/unallocated/future.py", "policy-engine") == (
        "unallocated/future.py"
    )
    assert (
        normalize_product_git_path("policy-engine-sibling/src/example.py", "policy-engine") is None
    )
    assert normalize_product_git_path("sibling/src/example.py", "policy-engine") is None
    assert normalize_product_git_path("src/example.py", "") == "src/example.py"
    unallocated = normalize_product_git_path("policy-engine/unallocated/future.py", "policy-engine")
    assert unallocated is not None
    for unknown_path in (
        unallocated,
        "unallocated/tests/evil.py",
        "arbitrary/benchmarks/foo.py",
        "policy-engine/unallocated/tests/evil.py",
        "policy-engine/src/module.py",
        "policy-engine/tests/unit/test_module.py",
        "policy-engine/docs/research/probe.py",
        "nested/policy-engine/src/evil.py",
        double_prefixed_source,
    ):
        with pytest.raises(AssertionError, match="unclassified Python/stub path"):
            classify_python_source_role(unknown_path)


def test_recursive_constructor_census_scans_executable_source_families() -> None:
    """Executable families retain actual alias resolution and unknown refusal."""

    repo_root = Path(__file__).resolve().parents[4]
    paths, filesystem_paths = _production_python_paths(repo_root)
    assert paths == filesystem_paths
    for relative_path in (
        "docs/superpowers/journals/family_probe.py",
        "dev-oracles/family_probe.py",
        "workers/family/tests/family_probe.py",
    ):
        assert classify_python_source_role(relative_path) == "production_capable"
        found, ports, unresolved = _scan_python_source(
            source="""
from polisyos.runtime.quality.generation_cycle import GenerationCycleController as Owner
Alias = Owner
def build():
    return Alias(repo_root=None)
""",
            module="synthetic.executable_family_probe",
            source_path=relative_path,
        )
        assert len(found) == 1
        assert found[0].source_path == relative_path
        assert found[0].target == (
            "polisyos.runtime.quality.generation_cycle.GenerationCycleController"
        )
        assert found[0].keyword_names == frozenset({"repo_root"})
        assert found[0].authority_scope is None
        assert not found[0].has_unresolved_keyword_expansion
        assert ports == unresolved == ()
    with pytest.raises(AssertionError, match="unclassified Python/stub path"):
        classify_python_source_role("unallocated/family_probe.py")


_REQUIRED_PROBES = (
    (
        "src/polisyos/runtime/http/services/acquisition_action_service.py",
        "_run_retained_native_model_input_use_n5",
        "direct_callable_presence_check",
    ),
    (
        "src/polisyos/runtime/quality/acquisition_evaluation_dispatch.py",
        "_candidate_retained_configured_cheap_continuation",
        "callable_collection_presence_check",
    ),
    (
        "src/polisyos/runtime/quality/acquisition_evaluation_dispatch.py",
        "reenter_after_candidate_acquisition_source",
        "callable_collection_presence_check",
    ),
)


def test_getattr_capability_probes_report_coordinates_without_path_exemptions() -> None:
    repo_root = Path(__file__).resolve().parents[4]
    for relative, member, reason in _REQUIRED_PROBES:
        source_path = repo_root / relative
        source = source_path.read_text(encoding="utf-8")
        calls = [
            node
            for node in ast.walk(ast.parse(source, filename=relative))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "GenerationCycleController"
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == member
        ]
        assert len(calls) == 1
        expected_line = calls[0].lineno
        expected_column = calls[0].col_offset + 1
        probes: list[_StructuralCapabilityProbe] = []
        _, _, ambiguous = _scan_python_source(
            source=source,
            module=_module_name(repo_root, source_path),
            source_path=relative,
            structural_probes=probes,
        )
        assert (
            _StructuralCapabilityProbe(
                module=_module_name(repo_root, source_path),
                source_path=relative,
                line=expected_line,
                column=expected_column,
                member=member,
                target="polisyos.runtime.quality.generation_cycle.GenerationCycleController",
                reason=reason,
            )
            in probes
        )
        assert not any(
            diagnostic.startswith(f"{relative}:{expected_line}:{expected_column}:")
            for diagnostic in ambiguous
        )

    synthetic = """from polisyos.runtime.quality.generation_cycle import GenerationCycleController as Owner
def direct():
    return callable(getattr(Owner, "_run_retained_native_model_input_use_n5", None))
required = (getattr(Owner, "reenter_after_candidate_acquisition_source", None),)
if any(not callable(item) for item in required):
    raise RuntimeError("missing capability")
"""
    probes: list[_StructuralCapabilityProbe] = []
    source_path = "generated/unrelated_capability_probe.py"
    parsed = ast.parse(synthetic, filename=source_path)
    via_source = _scan_python_source(
        source=synthetic,
        module="synthetic.capability_probe",
        source_path=source_path,
        structural_probes=probes,
    )
    via_tree_probes: list[_StructuralCapabilityProbe] = []
    via_tree = _scan_python_tree(
        tree=parsed,
        module="synthetic.capability_probe",
        source_path=source_path,
        structural_probes=via_tree_probes,
    )
    assert via_source == via_tree
    assert probes == via_tree_probes
    assert {probe.reason for probe in probes} == {
        "direct_callable_presence_check",
        "callable_collection_presence_check",
    }
    assert {probe.source_path for probe in probes} == {source_path}
    assert via_source[2] == ()


def test_getattr_aliases_and_used_values_remain_unresolved() -> None:
    source = """from builtins import getattr as resolve_member
from polisyos.runtime.quality.generation_cycle import GenerationCycleController as Owner
Alias = Owner
def use_member(dynamic_name):
    selected = resolve_member(Alias, dynamic_name, None)
    return selected()
"""
    source_path = "generated/assigned_dynamic_member.py"
    probes: list[_StructuralCapabilityProbe] = []
    constructors, _, ambiguous = _scan_python_source(
        source=source,
        module="synthetic.assigned_dynamic_member",
        source_path=source_path,
        structural_probes=probes,
    )
    expected_line = 5
    expected_column = source.splitlines()[expected_line - 1].index("resolve_member") + 1
    assert probes == []
    assert constructors == ()
    assert any(
        diagnostic.startswith(
            f"{source_path}:{expected_line}:{expected_column}:dynamic_target_resolution:"
        )
        for diagnostic in ambiguous
    )

    fixed_used = source.replace(
        "dynamic_name, None",
        '"_run_retained_native_model_input_use_n5", None',
    )
    _, _, fixed_ambiguity = _scan_python_source(
        source=fixed_used,
        module="synthetic.assigned_dynamic_member",
        source_path=source_path,
    )
    assert any("dynamic_target_resolution" in diagnostic for diagnostic in fixed_ambiguity)

    shadowed = """from polisyos.runtime.quality.generation_cycle import GenerationCycleController

def probe(replacement):
    GenerationCycleController = replacement
    return callable(getattr(GenerationCycleController, "_run_retained_native_model_input_use_n5", None))
"""
    shadowed_path = "generated/shadowed_controller_probe.py"
    shadowed_probes: list[_StructuralCapabilityProbe] = []
    _, _, shadowed_ambiguity = _scan_python_source(
        source=shadowed,
        module="synthetic.shadowed_controller_probe",
        source_path=shadowed_path,
        structural_probes=shadowed_probes,
    )
    shadowed_line, shadowed_source_line = next(
        (index, line)
        for index, line in enumerate(shadowed.splitlines(), start=1)
        if "getattr(" in line
    )
    shadowed_column = shadowed_source_line.index("getattr") + 1
    assert shadowed_probes == []
    assert any(
        diagnostic.startswith(
            f"{shadowed_path}:{shadowed_line}:{shadowed_column}:dynamic_target_resolution:"
        )
        for diagnostic in shadowed_ambiguity
    )


@pytest.mark.parametrize(
    "write",
    [
        "for Owner in items: pass",
        "Owner, other = pair",
        "(Owner := other)",
        "del Owner",
        "class Owner: pass",
        "def Owner(): pass",
    ],
)
def test_getattr_rebound_receiver_never_confirms_a_structural_probe(write: str) -> None:
    source = f"""from polisyos.runtime.quality.generation_cycle import GenerationCycleController as Owner
{write}
callable(getattr(Owner, "required", None))
"""
    probes: list[_StructuralCapabilityProbe] = []
    _, _, diagnostics = _scan_python_source(
        source=source,
        module="synthetic.rebound",
        source_path="arbitrary.py",
        structural_probes=probes,
    )
    assert not probes
    assert any(
        item.startswith("arbitrary.py:3:10:dynamic_target_resolution") for item in diagnostics
    )


@pytest.mark.parametrize(
    "body",
    [
        "    class Owner: pass\n    return callable(getattr(Owner, 'x', None))",
        "    def Owner(): pass\n    return callable(getattr(Owner, 'x', None))",
        "    module.GenerationCycleController = other\n    return callable(getattr(module.GenerationCycleController, 'x', None))",
    ],
)
def test_getattr_nested_or_mutable_bindings_stay_ambiguous(body: str) -> None:
    source = f"""from polisyos.runtime.quality.generation_cycle import GenerationCycleController as Owner
import polisyos.runtime.quality.generation_cycle as module
def probe(other):
{body}
"""
    probes: list[_StructuralCapabilityProbe] = []
    _, _, diagnostics = _scan_python_source(
        source=source, module="synthetic.rebound", source_path="nested.py", structural_probes=probes
    )
    assert not probes
    assert any("dynamic_target_resolution" in item for item in diagnostics)


def test_alias_and_keyword_mapping_cycles_terminate_with_unresolved_expansion() -> None:
    source = """from polisyos.runtime.quality.recursive_generation_cycle import RecursiveGenerationCycleController as Seed
First = Second
Second = First
Second = Seed
kwargs = {"repo_root": root, **next_kwargs}
next_kwargs = {"model_id": model, **kwargs}
def build():
    return First(**kwargs)
"""
    constructors, promotion_calls, ambiguous = _scan_python_source(
        source=source,
        module="synthetic.alias_and_keyword_cycle",
        source_path="generated/alias_and_keyword_cycle.py",
    )
    assert promotion_calls == ambiguous == ()
    assert len(constructors) == 1
    assert constructors[0].target.endswith("RecursiveGenerationCycleController")
    assert constructors[0].line == 8
    assert constructors[0].column == 12
    assert constructors[0].has_unresolved_keyword_expansion


def test_self_recursive_attribute_alias_keeps_concrete_target_and_marks_ambiguity() -> None:
    source = """from polisyos.runtime.quality.generation_cycle import GenerationCycleController as raw
raw = raw.__func__
def build():
    return raw(repo_root=root)
"""
    constructors, promotion_calls, ambiguous = _scan_python_source(
        source=source,
        module="synthetic.self_recursive_attribute_alias",
        source_path="generated/self_recursive_attribute_alias.py",
    )

    assert promotion_calls == ()
    assert len(constructors) == 1
    assert constructors[0].target == (
        "polisyos.runtime.quality.generation_cycle.GenerationCycleController"
    )
    assert len(ambiguous) == 1
    assert "recursive_attribute_alias_cycle:raw" in ambiguous[0]
    assert ambiguous[0].startswith("generated/self_recursive_attribute_alias.py:4:")


def test_indirect_attribute_alias_cycle_keeps_seed_and_marks_unresolved_use() -> None:
    source = """from polisyos.runtime.quality.generation_cycle import GenerationCycleController as owner
from polisyos.runtime.quality.generation_cycle import GenerationCycleController as stable
raw = owner.__func__
owner = raw
def build():
    return raw(repo_root=root), owner(repo_root=root), stable(repo_root=root)
"""
    constructors, promotion_calls, ambiguous = _scan_python_source(
        source=source,
        module="synthetic.indirect_attribute_alias_cycle",
        source_path="generated/indirect_attribute_alias_cycle.py",
    )

    assert promotion_calls == ()
    assert len(constructors) == 2
    assert all(
        row.target == "polisyos.runtime.quality.generation_cycle.GenerationCycleController"
        for row in constructors
    )
    assert len(ambiguous) == 2
    assert all("recursive_attribute_alias_cycle:" in row for row in ambiguous)
    assert any("recursive_attribute_alias_cycle:raw" in row for row in ambiguous)
    assert any("recursive_attribute_alias_cycle:owner" in row for row in ambiguous)


def test_cyclic_module_paths_preserve_constructor_port_and_unresolved_getattr() -> None:
    source = """import polisyos.runtime.quality.generation_cycle as mod
alias = mod
mod = alias.GenerationCycleController
port = port._promotion_port
def build():
    mod(repo_root=root)
    port()
    return callable(getattr(mod, "required", None))
"""
    probes: list[_StructuralCapabilityProbe] = []
    constructors, ports, ambiguous = _scan_python_source(
        source=source,
        module="synthetic.cyclic_module",
        source_path="generated/cyclic_module.py",
        structural_probes=probes,
    )
    assert [(row.line, row.target) for row in constructors] == [
        (6, "polisyos.runtime.quality.generation_cycle.GenerationCycleController")
    ]
    assert [(row.line, row.target) for row in ports] == [(7, "self._promotion_port")]
    assert not probes
    assert any("recursive_attribute_alias_cycle:mod" in row for row in ambiguous)
    assert any("recursive_attribute_alias_cycle:port" in row for row in ambiguous)
    assert any("dynamic_target_resolution:" in row for row in ambiguous)


def test_same_size_source_change_updates_structural_probe_and_tree_result() -> None:
    from hashlib import sha256

    first = """from polisyos.runtime.quality.generation_cycle import GenerationCycleController as Owner
def probe():
    return callable(getattr(Owner, "_run_retained_native_model_input_use_n5", None))
"""
    second = first.replace(
        "_run_retained_native_model_input_use_n5",
        "_run_retained_native_model_input_use_n6",
    )
    assert len(first.encode()) == len(second.encode())
    assert sha256(first.encode()).digest() != sha256(second.encode()).digest()
    first_probes: list[_StructuralCapabilityProbe] = []
    second_probes: list[_StructuralCapabilityProbe] = []
    first_result = _scan_python_source(
        source=first,
        module="synthetic.same_size",
        source_path="generated/same_size.py",
        structural_probes=first_probes,
    )
    second_result = _scan_python_tree(
        tree=ast.parse(second, filename="generated/same_size.py"),
        module="synthetic.same_size",
        source_path="generated/same_size.py",
        structural_probes=second_probes,
    )
    assert first_result[:2] == second_result[:2]
    assert first_probes[0].member == "_run_retained_native_model_input_use_n5"
    assert second_probes[0].member == "_run_retained_native_model_input_use_n6"
    assert first_probes != second_probes


def test_recursive_constructor_denominator_has_no_unwrapped_n9_call() -> None:
    repo_root = Path(__file__).resolve().parents[4]
    git_paths, filesystem_paths = _production_python_paths(repo_root)
    assert git_paths == filesystem_paths

    constructors: list[_CallSite] = []
    promotion_calls: list[_CallSite] = []
    ambiguous: list[str] = []
    structural_probes: list[_StructuralCapabilityProbe] = []
    for relative_path in sorted(git_paths):
        source_path = repo_root / relative_path
        found_constructors, found_ports, found_ambiguous = _scan_python_source(
            source=source_path.read_text(encoding="utf-8"),
            module=_module_name(repo_root, source_path),
            source_path=relative_path,
            structural_probes=structural_probes,
        )
        constructors.extend(found_constructors)
        promotion_calls.extend(found_ports)
        ambiguous.extend(found_ambiguous)
    _assert_constructor_contract(tuple(constructors), tuple(promotion_calls), tuple(ambiguous))
    observed_probes = {
        (probe.source_path, probe.member, probe.reason) for probe in structural_probes
    }
    assert set(_REQUIRED_PROBES) <= observed_probes

    # The denominator and alias resolver are themselves falsified, rather than trusted by form.
    sample = next(iter(git_paths))
    with pytest.raises(AssertionError):
        assert git_paths - {sample} == filesystem_paths
    aliased, _, alias_ambiguity = _scan_python_source(
        source="""
from polisyos.runtime.quality.recursive_generation_cycle import (
    RecursiveGenerationCycleController as ImportedController,
)
Alias = ImportedController
def build():
    return Alias(repo_root=None, model_id=None, promotion_runtime=runtime)
""",
        module="synthetic.alias_probe",
        source_path="synthetic/alias_probe.py",
    )
    assert alias_ambiguity == ()
    assert len(aliased) == 1
    assert aliased[0].target.endswith("RecursiveGenerationCycleController")

    expanded, _, expansion_ambiguity = _scan_python_source(
        source="""
from polisyos.runtime.quality.generation_cycle import GenerationCycleController
kwargs: dict[str, object] = {}
if refresh is not None:
    kwargs = {"cycle_substrate_context": context, "candidate_simulation_handoff": handoff}
def build():
    return GenerationCycleController(repo_root=root, **kwargs)
""",
        module="synthetic.static_keyword_expansion_probe",
        source_path="synthetic/static_keyword_expansion_probe.py",
    )
    assert expansion_ambiguity == ()
    assert len(expanded) == 1
    assert expanded[0].keyword_names == frozenset(
        {"repo_root", "cycle_substrate_context", "candidate_simulation_handoff"}
    )
    assert not expanded[0].has_unresolved_keyword_expansion

    unresolved, _, unresolved_ambiguity = _scan_python_source(
        source="""
from polisyos.runtime.quality.generation_cycle import GenerationCycleController
def build(**kwargs):
    return GenerationCycleController(repo_root=root, **kwargs)
""",
        module="synthetic.unresolved_keyword_expansion_probe",
        source_path="synthetic/unresolved_keyword_expansion_probe.py",
    )
    assert unresolved_ambiguity == ()
    assert len(unresolved) == 1
    assert unresolved[0].has_unresolved_keyword_expansion

    _, _, star_ambiguity = _scan_python_source(
        source="""
from polisyos.runtime.quality.recursive_generation_cycle import *
RecursiveGenerationCycleController(
    repo_root=None, model_id=None, promotion_runtime=runtime,
)
""",
        module="synthetic.star_probe",
        source_path="synthetic/star_probe.py",
    )
    assert any("target_module_star_import" in row for row in star_ambiguity)
    _, _, shadow_ambiguity = _scan_python_source(
        source="""
from polisyos.runtime.quality.recursive_generation_cycle import (
    RecursiveGenerationCycleController,
)
def build(RecursiveGenerationCycleController):
    return RecursiveGenerationCycleController(
        repo_root=None, model_id=None, promotion_runtime=runtime,
    )
""",
        module="synthetic.shadow_probe",
        source_path="synthetic/shadow_probe.py",
    )
    assert any("RecursiveGenerationCycleController" in row for row in shadow_ambiguity)
    _, aliased_ports, port_alias_ambiguity = _scan_python_source(
        source="""
class Probe:
    def promote(self):
        port = self._promotion_port
        return port(
            admitted_batch=batch,
            problem=problem,
            deployment_identity=identity,
        )
""",
        module="synthetic.port_alias_probe",
        source_path="synthetic/port_alias_probe.py",
    )
    assert port_alias_ambiguity == ()
    assert len(aliased_ports) == 1
    assert aliased_ports[0].keyword_names == frozenset(
        {"admitted_batch", "problem", "deployment_identity"}
    )
    _, dynamic_ports, dynamic_port_ambiguity = _scan_python_source(
        source="""
class Probe:
    def promote(self):
        return getattr(self, "_promotion_port")(
            admitted_batch=batch,
            problem=problem,
            deployment_identity=identity,
        )
""",
        module="synthetic.dynamic_port_probe",
        source_path="synthetic/dynamic_port_probe.py",
    )
    assert dynamic_port_ambiguity == ()
    assert len(dynamic_ports) == 1
    assert dynamic_ports[0].keyword_names == frozenset(
        {"admitted_batch", "problem", "deployment_identity"}
    )

    missing_runtime = tuple(
        replace(
            row,
            keyword_names=row.keyword_names - {"promotion_runtime"},
        )
        if row.target.endswith("GenerationCycleController")
        else row
        for row in constructors
    )
    with pytest.raises(AssertionError):
        _assert_constructor_contract(missing_runtime, tuple(promotion_calls), tuple(ambiguous))
    with pytest.raises(AssertionError):
        _assert_constructor_contract(
            (*constructors, constructors[0]), tuple(promotion_calls), tuple(ambiguous)
        )
    unscoped_verification = tuple(
        replace(row, authority_scope=None) if row.authority_scope == "contract_testing" else row
        for row in constructors
    )
    with pytest.raises(AssertionError):
        _assert_constructor_contract(
            unscoped_verification,
            tuple(promotion_calls),
            tuple(ambiguous),
        )
    shaped_production_port = tuple(
        replace(row, keyword_names=frozenset({"summaries", "problem"}))
        if "admitted_batch" in row.keyword_names
        else row
        for row in promotion_calls
    )
    with pytest.raises(AssertionError):
        _assert_constructor_contract(tuple(constructors), shaped_production_port, tuple(ambiguous))
    unresolved_expansion = tuple(
        replace(row, has_unresolved_keyword_expansion=True)
        if row.source_path.endswith("acquisition_world_growth.py")
        else row
        for row in constructors
    )
    with pytest.raises(AssertionError):
        _assert_constructor_contract(unresolved_expansion, tuple(promotion_calls), tuple(ambiguous))


def test_task_44_public_export_denominator_is_exact() -> None:
    import polisyos.core.contracts as core_contracts
    import polisyos.scientist.validation as scientist_validation
    from polisyos.core.contracts import control, decision_validity
    from polisyos.scientist.validation import decision_validity as scientist_decision_validity

    # Freeze the module and package contracts independently. Capture helpers
    # are package exports, while source receipts remain local to the owner.
    shared_decision_names = (
        "DecisionBasisSection",
        "DecisionDependencyEvent",
        "DecisionDependencyKind",
        "DecisionDependencyRef",
        "DecisionLifecycleJob",
        "DecisionLifecycleJobKind",
        "DecisionLifecycleJobState",
        "DecisionTriggerRecord",
        "DecisionTriggerSpec",
        "DecisionTriggerType",
        "DecisionValidityEnvelope",
        "DecisionValidityEpochImpactOwnerRow",
        "DecisionValidityEpochImpactSnapshot",
        "DecisionValidityEpochImpactSnapshotHandle",
        "DecisionValidityEpochImpactTarget",
        "DecisionValidityEvaluation",
        "DecisionValidityStatus",
        "DecisionValidityTransition",
        "EpochDenominatorReconciliationAdmissionBinding",
        "EpochTransitionDenominatorMappingRow",
        "EpochTransitionDenominatorReconciliationHandle",
        "EpochTransitionDenominatorReconciliationReader",
        "EpochTransitionDenominatorReconciliationReceipt",
        "EpochTransitionVerificationReceipt",
        "EpochTransitionVerifier",
        "EpochValidityAuthorityGate",
        "EpochValidityBatchCompletionStatement",
        "EpochValidityBatchReceipt",
        "EpochValidityBatchTarget",
        "EpochValidityCompletedBatchEvidenceDenominator",
        "EpochValidityCompletedBatchEvidenceResolver",
        "EpochValidityGateNonReceipt",
        "EpochValidityGateReceipt",
        "EpochValidityN9EvidenceResolver",
        "EpochValidityN9Projection",
        "EpochValidityPendingBatch",
        "EpochValidityPreN9SubjectAuthority",
        "PersistedDecisionValidityEpochImpactSnapshot",
        "PersistedEpochTransitionDenominatorReconciliation",
        "PersistedEpochValidityBatchEvidence",
        "PersistedEpochValidityGateEvidence",
        "PersistedPreN9AdmittedCandidateBatch",
        "PersistedPreN9EpochValiditySubject",
        "PreN9AdmittedCandidate",
        "PreN9EpochValiditySubjectStatement",
    )
    expected_owner_names = (
        *shared_decision_names,
        "RegisteredMaterialization",
        "RegisteredSQLAdmissionBinding",
        "RegisteredSQLUseContract",
        "SourceAdmissionCarrier",
        "SourceAdmissionReceipt",
        "SourceCurrentUseProjection",
        "SourceRegistrationReceipt",
        "source_admission_basis_digest",
    )
    expected_decision_names = (
        *shared_decision_names,
        "DecisionMonitoringConsentTerms",
        "DecisionMonitoringCostAssessment",
        "EpochValidityOwnerSnapshot",
        "RegisteredSQLAdmissionBinding",
        "RegisteredSQLCapture",
        "RegisteredSQLUseContract",
        "registered_sql_capture_input_refs",
    )
    expected_control_facade_names = (
        "CatalogRunProfile",
        "CausalFrontierAreaRecord",
        "CausalFrontierEdgeRecord",
        "CausalFrontierExposureRecord",
        "CausalFrontierOutputRefs",
        "CausalFrontierSAEEstimate",
        "CausalFrontierSAERequest",
        "CausalFrontierSAEResponse",
        "CacheEntryInfo",
        "CacheStatusResponse",
        "ConnectorInfo",
        "ConnectorsListResponse",
        "ControlFailureEnvelope",
        "ControlJobCancellationRequest",
        "ControlJobResponse",
        "ControlJobState",
        "ControlOutboxEventInfo",
        "ControlOutboxEventsResponse",
        "ControlWorkerLeaseInfo",
        "ControlWorkersResponse",
        "DatasetFetchSpecRequest",
        "DecisionValidityEventRequest",
        "DecisionValidityEventResponse",
        "DecisionValidityLifecycleSummary",
        "DecisionValidityPendingReview",
        "DecisionValiditySummaryResponse",
        "EpochValidityBatchRequest",
        "EpochValidityBatchResponse",
        "DataSourceBinding",
        "ExecutionProfile",
        "ExploratoryQuestionSelection",
        "FetchPlan",
        "WorkflowDataSourceBinding",
        "IngestRequest",
        "IngestResponse",
        "LegalQueryGenerationBasisKind",
        "LegalQueryGenerationIntentV1",
        "LexSearchRequest",
        "LexSearchResponse",
        "LexSearchResultItem",
        "LexSourceRelationRefusal",
        "NaturalLanguageRunRequest",
        "ObservationalHTERequestV2",
        "ObservationalRunInput",
        "ObservationalRunMethodSelection",
        "ProductionApprovalCurrentnessReceipt",
        "RegisteredSQLGraphInputSelection",
        "RunBudgetScope",
        "RunLaunchResponse",
        "WorkflowRunRequest",
        "WorkflowStressObjectiveAdmission",
        "WorkflowStressObjectiveIntent",
        "WorldModelCorrectionRequest",
        "require_production_approval_currentness_receipt",
    )
    control_epoch_names = ("EpochValidityBatchRequest", "EpochValidityBatchResponse")
    decision_direct_only_names = (
        "DecisionDependencyEvent",
        "DecisionLifecycleJob",
        "DecisionLifecycleJobKind",
        "DecisionLifecycleJobState",
        "DecisionValidityTransition",
    )
    control_direct_only_names = ("DecisionValidityEventResponse", "ExploratoryQuestionSelection")
    core_control_names = tuple(core_contracts._MODULE_SYMBOLS[".control"])
    core_decision_names = tuple(core_contracts._MODULE_SYMBOLS[".decision_validity"])
    contract = {
        "expected_decision_names": expected_decision_names,
        "expected_owner_names": expected_owner_names,
        "decision_owner_names": set(decision_validity.__all__),
        "decision_facade_names": set(core_decision_names),
        "decision_star_names": set(core_contracts.__all__) & set(expected_decision_names),
        "decision_direct_only_names": decision_direct_only_names,
        "expected_control_facade_names": expected_control_facade_names,
        "control_facade_names": set(core_control_names),
        "control_star_names": set(core_contracts.__all__) & set(expected_control_facade_names),
        "control_direct_only_names": control_direct_only_names,
        "control_owner_names": set(control.__all__),
        "control_owner_attributes": set(dir(control)),
        "scientist_names": set(scientist_validation.__all__),
        "scientist_lazy_names": set(scientist_validation._LAZY_IMPORTS),
        "scientist_service_names": tuple(scientist_decision_validity.__all__),
        "scientist_service_bindings": {
            name: scientist_validation._LAZY_IMPORTS.get(name)
            for name in scientist_decision_validity.__all__
        },
        "core_public_names": set(core_contracts.__all__),
        "core_dir_names": set(dir(core_contracts)),
        "core_lazy_imports": dict(core_contracts._LAZY_IMPORTS),
    }
    _assert_task_44_export_contract(**contract)

    assert tuple(decision_validity.__all__) == expected_owner_names
    assert tuple(name for name in core_control_names if name.startswith("EpochValidityBatch")) == (
        control_epoch_names
    )

    decision_star_names = set(expected_decision_names) - set(decision_direct_only_names)
    control_star_names = set(expected_control_facade_names) - set(control_direct_only_names)
    for owner, names, star_names in (
        (decision_validity, expected_decision_names, decision_star_names),
        (control, expected_control_facade_names, control_star_names),
    ):
        for name in names:
            assert name in dir(core_contracts)
            assert (name in core_contracts.__all__) == (name in star_names)
            assert getattr(core_contracts, name) is getattr(owner, name)

    for name in scientist_decision_validity.__all__:
        assert name in scientist_validation.__all__
        assert name in dir(scientist_validation)
        assert getattr(scientist_validation, name) is getattr(scientist_decision_validity, name)

    assert tuple(scientist_decision_validity.__all__) == ("DecisionValidityService",)
    for forbidden in (
        "_DecisionValidityStateStore",
        "DecisionValidityStateStore",
        "UnconfiguredEpochTransitionVerifier",
    ):
        assert forbidden not in scientist_validation.__dict__

    # Removal and retargeting probes change real public members while retaining
    # the surrounding marker/schema shapes.
    for key, names in (
        ("decision_owner_names", contract["decision_owner_names"] - {"SourceAdmissionReceipt"}),
        ("decision_facade_names", contract["decision_facade_names"] - {"RegisteredSQLCapture"}),
        ("core_public_names", contract["core_public_names"] | {"SourceAdmissionReceipt"}),
        ("control_star_names", contract["control_star_names"] | {"ExploratoryQuestionSelection"}),
    ):
        with pytest.raises(AssertionError):
            _assert_task_44_export_contract(**{**contract, key: names})
    with pytest.raises(AssertionError):
        _assert_task_44_export_contract(
            **{
                **contract,
                "decision_owner_names": contract["decision_owner_names"]
                - {"DecisionValidityEpochImpactOwnerRow"},
            }
        )
    with pytest.raises(AssertionError):
        _assert_task_44_export_contract(
            **{
                **contract,
                "control_facade_names": contract["control_facade_names"]
                - {"EpochValidityBatchResponse"},
            }
        )
    with pytest.raises(AssertionError):
        _assert_task_44_export_contract(
            **{
                **contract,
                "decision_star_names": contract["decision_star_names"] - {"DecisionBasisSection"},
            }
        )
    with pytest.raises(AssertionError):
        _assert_task_44_export_contract(
            **{
                **contract,
                "control_owner_names": contract["control_owner_names"]
                | {"UnconfiguredEpochTransitionVerifier"},
            }
        )
    with pytest.raises(AssertionError):
        _assert_task_44_export_contract(
            **{
                **contract,
                "scientist_names": contract["scientist_names"] | {"DecisionValidityStateStore"},
            }
        )
    retargeted_core = dict(contract["core_lazy_imports"])
    retargeted_core["DecisionValidityEpochImpactOwnerRow"] = "polisyos.core.contracts.control"
    with pytest.raises(AssertionError):
        _assert_task_44_export_contract(**{**contract, "core_lazy_imports": retargeted_core})
    retargeted_scientist = dict(contract["scientist_service_bindings"])
    retargeted_scientist["DecisionValidityService"] = (
        "polisyos.scientist.validation.benchmarks",
        "DecisionValidityService",
    )
    with pytest.raises(AssertionError):
        _assert_task_44_export_contract(
            **{**contract, "scientist_service_bindings": retargeted_scientist}
        )


@pytest.mark.parametrize(
    "shadow_target",
    ["run", "_promote_completed_generation", "deployment_identity_refusal"],
)
@pytest.mark.asyncio
async def test_implicit_contract_testing_candidate_rejects_instance_shadowed_n9_methods(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shadow_target: str,
) -> None:
    """Canonical instances with shadowed dispatch methods cannot enter implicit N6."""

    from polisyos.runtime.quality.promotion_sequence import CanonicalN9PromotionPort
    from tests.unit.runtime.quality.test_generation_cycle import _budget, _problem

    problem = _problem(f"contract_candidate_instance_shadow_{shadow_target}_{uuid4().hex}")
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
    )
    side_effects = {"shadowed_dispatch": 0}
    child = GenerationCycleController(repo_root=tmp_path)

    def forbidden_shadow(*args, **kwargs):
        del args, kwargs
        side_effects["shadowed_dispatch"] += 1
        raise AssertionError(f"instance-shadowed {shadow_target} was invoked")

    if shadow_target == "run":
        child.run = forbidden_shadow
    elif shadow_target == "_promote_completed_generation":
        child._promote_completed_generation = forbidden_shadow

        async def route_to_shadowed_promotion(self, problem, **kwargs):
            del kwargs
            self._promote_completed_generation(summaries=(), problem=problem)
            raise AssertionError("shadowed promotion returned unexpectedly")

        monkeypatch.setattr(GenerationCycleController, "run", route_to_shadowed_promotion)
    else:
        child._promotion_port.deployment_identity_refusal = forbidden_shadow

        async def route_to_shadowed_port(self, problem, **kwargs):
            del problem, kwargs
            self._promotion_port.deployment_identity_refusal(None)
            raise AssertionError("shadowed port method returned unexpectedly")

        monkeypatch.setattr(GenerationCycleController, "run", route_to_shadowed_port)

    assert type(child) is GenerationCycleController
    assert type(child._promotion_port) is CanonicalN9PromotionPort
    outer = RecursiveGenerationCycleController.for_contract_testing(
        cycle_controller_factory=lambda _node_ref, _problem: child,
        repo_root=tmp_path,
    )
    with pytest.raises(
        RecursiveGenerationCycleError,
        match="recursive_contract_testing_candidate_n9_owner_not_established",
    ):
        await outer.run(
            graph,
            problems_by_node={root_ref: problem},
            budget_state=_budget(),
            recursive_budget=RecursiveCycleBudget(
                max_depth=0,
                max_nodes=1,
                min_cycles_per_leaf=1,
                max_cycles_per_leaf=1,
            ),
        )
    assert side_effects == {"shadowed_dispatch": 0}


@pytest.mark.asyncio
async def test_implicit_contract_testing_candidate_completes_without_n9_authority(
    tmp_path: Path,
) -> None:
    """The canonical candidate route completes while carrying unissued authority."""

    from tests.unit.runtime.quality.test_generation_cycle import (
        PendingN8ValuePort,
        _budget,
        _CounterexampleAwareGenerator,
        _CurrentValidGrounding,
        _problem,
    )

    problem = _problem(f"contract_candidate_positive_{uuid4().hex}")
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
    )
    child = GenerationCycleController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=_CurrentValidGrounding(),
        value_port=PendingN8ValuePort(),
        repo_root=tmp_path,
    )
    outer = RecursiveGenerationCycleController.for_contract_testing(
        cycle_controller_factory=lambda _node_ref, _problem: child,
        repo_root=tmp_path,
    )

    routed = await outer.run(
        graph,
        problems_by_node={root_ref: problem},
        budget_state=_budget(),
        recursive_budget=RecursiveCycleBudget(
            max_depth=0,
            max_nodes=1,
            min_cycles_per_leaf=1,
            max_cycles_per_leaf=2,
        ),
    )

    leaf = routed.leaf_nodes[0]
    assert leaf.cycle_run is not None
    assert leaf.cycle_run.terminal_status == "completed"
    assert leaf.cycle_run.promotion_port.status == "not_promoted"
    assert leaf.cycle_run.promotion_port.receipts == ()
    assert leaf.cycle_run.promotion_port.certified_candidate_ids == ()


@pytest.mark.asyncio
async def test_contract_testing_candidate_leaf_uses_parent_bound_cas(tmp_path: Path) -> None:
    """A scripted candidate leaf shares the parent CAS without gaining N9 authority."""

    from tests.unit.runtime.quality.test_generation_cycle import (
        PendingN8ValuePort,
        _budget,
        _CounterexampleAwareGenerator,
        _CurrentValidGrounding,
        _problem,
    )

    store = FileSystemCAS(tmp_path / "candidate-cas")
    problem = _problem(f"contract_candidate_shared_cas_{uuid4().hex}")
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
    )
    child = GenerationCycleController(
        generation_port=_CounterexampleAwareGenerator(),
        grounding_port=_CurrentValidGrounding(),
        value_port=PendingN8ValuePort(),
        repo_root=tmp_path,
        authority_scope="contract_testing",
        artifact_store=store,
    )
    outer = RecursiveGenerationCycleController.for_contract_testing(
        cycle_controller_factory=lambda _node_ref, _problem: child,
        repo_root=tmp_path,
        artifact_store=store,
    )

    routed = await outer.run(
        graph,
        problems_by_node={root_ref: problem},
        budget_state=_budget(),
        recursive_budget=RecursiveCycleBudget(
            max_depth=0,
            max_nodes=1,
            min_cycles_per_leaf=1,
            max_cycles_per_leaf=2,
        ),
    )

    leaf = routed.leaf_nodes[0].cycle_run
    assert routed.authority_scope == "contract_testing"
    assert leaf is not None
    assert leaf.synthetic is True
    assert leaf.promotion_port.status == "not_promoted"
    assert leaf.promotion_port.receipts == ()


@pytest.mark.parametrize(
    "invalid_owner",
    [
        "wrong_cas",
        "parent_wrapper",
        "leaf_subclass",
        "n9_port_subclass",
        "n9_method_override",
        "promotion_runtime",
    ],
)
@pytest.mark.asyncio
async def test_contract_testing_candidate_rejects_cas_or_n9_owner_transplant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invalid_owner: str,
) -> None:
    """Same-CAS candidate routing retains exact parent, leaf, and N9 owner checks."""

    from tests.unit.runtime.quality.test_generation_cycle import _budget, _problem

    parent_store = FileSystemCAS(tmp_path / "parent-cas")
    leaf_store = (
        FileSystemCAS(tmp_path / "leaf-cas") if invalid_owner == "wrong_cas" else parent_store
    )
    problem = _problem(f"contract_candidate_bad_owner_{invalid_owner}_{uuid4().hex}")
    problem_ref = gy_content_hash(problem.model_dump(mode="json"))
    root_ref = f"design-problem://{problem_ref.removeprefix('sha256:')}"
    graph = derive_recursive_design_graph(
        design_ref=root_ref,
        module_refs=(),
        parent_child_edges=(),
        rule_version_ref="polisyos.runtime.recursive_generation_cycle.v1",
    )

    class LeafSubclass(GenerationCycleController):
        pass

    leaf_type = LeafSubclass if invalid_owner == "leaf_subclass" else GenerationCycleController
    child_kwargs = {
        "repo_root": tmp_path,
        "authority_scope": "contract_testing",
        "artifact_store": leaf_store,
    }
    if invalid_owner == "promotion_runtime":
        child_kwargs["promotion_runtime"] = PromotionRuntime(store=leaf_store)
    child = leaf_type(**child_kwargs)
    if invalid_owner == "n9_port_subclass":
        from polisyos.runtime.quality.promotion_sequence import CanonicalN9PromotionPort

        class PromotionPortSubclass(CanonicalN9PromotionPort):
            pass

        child._promotion_port = PromotionPortSubclass()
    if invalid_owner == "n9_method_override":
        child._promotion_port.deployment_identity_refusal = lambda _identity: None

    class ParentWrapper(RecursiveGenerationCycleController):
        pass

    parent_type = (
        ParentWrapper if invalid_owner == "parent_wrapper" else RecursiveGenerationCycleController
    )
    outer = parent_type.for_contract_testing(
        cycle_controller_factory=lambda _node_ref, _problem: child,
        repo_root=tmp_path,
        artifact_store=parent_store,
    )

    async def n6_must_not_run(self, *args, **kwargs):
        del self, args, kwargs
        raise AssertionError("invalid owner reached N6")

    monkeypatch.setattr(GenerationCycleController, "run", n6_must_not_run)
    with pytest.raises(
        RecursiveGenerationCycleError,
        match="recursive_contract_testing_candidate_n9_owner_not_established",
    ):
        await outer.run(
            graph,
            problems_by_node={root_ref: problem},
            budget_state=_budget(),
            recursive_budget=RecursiveCycleBudget(
                max_depth=0,
                max_nodes=1,
                min_cycles_per_leaf=1,
                max_cycles_per_leaf=1,
            ),
        )


def test_recursive_child_capsule_resolves_complete_owned_inputs_and_refuses_transplants(
    tmp_path: Path,
) -> None:
    """Full problem/current configuration survives CAS; a parent marker cannot substitute."""
    from polisyos.runtime.quality.candidate_simulation import (
        CandidateScenarioN5Config,
        CandidateScenarioSetToRule,
        CandidateSimulationContextHandoff,
        CandidateSimulationContextInputs,
        CandidateSimulationScenarioProfile,
    )
    from polisyos.runtime.quality.cycle_substrate import (
        ConfiguredCandidateSimulationContextAdmissionOwner,
        CycleSubstrateContextArtifactOwner,
        cycle_job_profile_selection_ref,
    )
    from polisyos.runtime.quality.joint_simulation_horizon import HorizonSpec
    from polisyos.runtime.quality.recursive_generation_cycle import (
        RecursiveLeafContextCapsule,
        RecursiveLeafContextOwner,
    )
    from tests.unit.runtime.quality.test_cycle_substrate import (
        _authenticated_tenant_scope,
        _cycle_context,
        _design_problem,
        _registry,
        _TestCurrentJobExecutionOwner,
        _world_record,
    )

    problem = _design_problem()
    registry = _registry("education")
    world = _world_record(
        "education",
        registry,
        region_or_jurisdiction="UA",
        policy_slot_ids=("education.teaching_method", "learning_outcomes"),
    )
    context = _cycle_context(
        registry=registry,
        world_model_record=world,
        design_problem_ref=gy_content_hash(problem.model_dump(mode="json")),
    )
    profile_payload = {
        "schema_version": "policyos.runtime.candidate_simulation_profile.v2",
        "profile_id": "bounded-child-profile",
        "purpose": "synthetic_candidate_scenario",
        "profile_selection_ref": cycle_job_profile_selection_ref(problem),
        "context_inputs": CandidateSimulationContextInputs(
            substrate_registry=context.substrate_registry,
            selected_registry_entry_hashes=context.selected_registry_entry_hashes,
            world_model_record=world,
            intervention_substrate=context.intervention_substrate,
            candidate_levers=(),
            transport_context=None,
            source_pack_content_hash=context.source_pack_content_hash,
            substrate_input_content_hash=context.substrate_input_content_hash,
        ).model_dump(mode="json"),
        "rule": CandidateScenarioSetToRule(
            operator_kind="teaching_method_set_to",
            parameter_id="intensity",
            target_world_slot="education.teaching_method",
            unit_id="synthetic_score",
            minimum=0,
            maximum=1,
        ).model_dump(mode="json"),
        "n5": CandidateScenarioN5Config(
            budget_ref="budget://bounded-child",
            horizon=HorizonSpec(start=0, end=0, step=1),
            baseline_state={"education.teaching_method": 0.0, "learning_outcomes": 0.0},
            seed=7,
            replications=2,
        ).model_dump(mode="json"),
        "limitations": (
            "scenario_only",
            "real_profile_not_established",
            "real_time_not_established",
            "grounding_not_established",
            "s8_blocked",
            "n9_not_admitted",
        ),
    }
    profile = CandidateSimulationScenarioProfile.model_validate(
        {**profile_payload, "content_hash": gy_content_hash(profile_payload)}
    )
    store = FileSystemCAS(tmp_path / "child-cas")
    job_owner = _TestCurrentJobExecutionOwner("child-job", "child-run")
    context_owner = CycleSubstrateContextArtifactOwner(store=store, control_store=job_owner)
    admission_owner = ConfiguredCandidateSimulationContextAdmissionOwner(
        profiles=(profile,),
        store=store,
    )
    owner = RecursiveLeafContextOwner(
        store=store,
        context_owner=context_owner,
        admission_owner=admission_owner,
    )
    scope = {"tenant_id": "child-tenant", "cell_id": "child-cell"}
    expected = {
        "node_ref": "design://child",
        "parent_ref": "design://parent",
        "problem": problem,
        "expected_job_id": "child-job",
        "expected_run_id": "child-run",
        "expected_tenant_id": "child-tenant",
        "expected_cell_id": "child-cell",
    }
    with _authenticated_tenant_scope(**scope):
        offer = admission_owner.admit_context(
            problem=problem,
            job_id="child-job",
            run_id="child-run",
            **scope,
        )
        assert offer is not None
        context_ref = context_owner.persist_for_current_job(offer.context, problem=problem)
        handoff = CandidateSimulationContextHandoff(
            context=offer.context,
            context_job_ref=context_ref,
            profile=profile,
            profile_config_ref=offer.profile_config_ref,
            job_id="child-job",
            run_id="child-run",
            **scope,
        )
        payload = {
            "schema_version": "policyos.runtime.recursive_leaf_context.v1",
            "authority_purpose": "candidate_leaf_replay_only",
            "node_ref": "design://child",
            "parent_ref": "design://parent",
            "problem": problem.model_dump(mode="json"),
            "handoff": handoff.model_dump(mode="json"),
        }
        capsule = RecursiveLeafContextCapsule.model_validate(
            {**payload, "content_hash": gy_content_hash(payload)}
        )
        capsule_ref = owner.persist(capsule)
        assert owner.read(capsule_ref, **expected) == capsule
        assert capsule.problem.authority_profile == problem.authority_profile
        assert capsule.authority_purpose == "candidate_leaf_replay_only"
        import asyncio

        graph = derive_recursive_design_graph(
            design_ref="design://parent",
            module_refs=("design://child",),
            parent_child_edges=(("design://parent", "design://child"),),
            rule_version_ref="test://bounded-child-currentness",
        )
        controller = build_default_recursive_generation_cycle_controller(
            promotion_runtime=PromotionRuntime(store=store),
        )
        from tests.unit.runtime.quality.test_generation_cycle import _budget

        with pytest.raises(ValueError, match="recursive_child_context_owner_not_established"):
            asyncio.run(
                controller.run(
                    graph,
                    problems_by_node={"design://parent": problem, "design://child": problem},
                    budget_state=_budget(),
                    recursive_budget=RecursiveCycleBudget(
                        max_depth=1,
                        max_nodes=2,
                        min_cycles_per_leaf=1,
                        max_cycles_per_leaf=1,
                    ),
                    cycle_substrate_contexts_by_node={"design://child": handoff.context},
                    candidate_simulation_handoffs_by_node={"design://child": handoff},
                    candidate_simulation_currentness_resolvers_by_node={
                        "design://child": lambda: True
                    },
                    execution_intents_by_node={"design://child": "simulate_only"},
                )
            )
        # Content hashes/markers remain valid; foreign actual problem fails.
        changed = problem.model_copy(update={"problem_statement": "Different child objective"})
        transplanted = {**payload, "problem": changed.model_dump(mode="json")}
        with pytest.raises(ValueError, match="recursive_leaf_capsule_full_problem_mismatch"):
            RecursiveLeafContextCapsule.model_validate(
                {**transplanted, "content_hash": gy_content_hash(transplanted)}
            )
        with pytest.raises(ValueError, match="recursive_leaf_capsule_reader_binding_mismatch"):
            owner.read(capsule_ref, **{**expected, "node_ref": "design://foreign"})
        with pytest.raises(ValueError, match="historical_binding_mismatch"):
            owner.read(capsule_ref, **{**expected, "expected_job_id": "foreign-job"})
        # Historical replay retains the artifact after its execution lease;
        # current execution admission independently refuses a changed job.
        job_owner.record.job_id = "new-current-job"
        with pytest.raises(ValueError, match="cycle_substrate_context_job_binding_mismatch"):
            owner.require_current(capsule)
        assert owner.read(capsule_ref, **expected) == capsule
        no_profile_owner = RecursiveLeafContextOwner(
            store=store,
            context_owner=context_owner,
            admission_owner=ConfiguredCandidateSimulationContextAdmissionOwner(
                profiles=(),
                store=store,
            ),
        )
        with pytest.raises(ValueError, match="recursive_leaf_configured_profile_not_current"):
            no_profile_owner.read(capsule_ref, **expected)
