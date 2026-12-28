"""Temporal logic contracts for governance/compliance policy constraints."""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
from functools import partial
from typing import TYPE_CHECKING, Annotated, Literal, assert_never

from pydantic import Field, model_validator

from polisyos.ir._internal.validation import (
    ensure_non_empty_dotted_path,
    validate_selector_expr,
    validate_selector_predicate_shape,
)
from polisyos.ir.kernel.base import ID_PATTERN, KernelModel

if TYPE_CHECKING:
    from polisyos.ir.governance.selector_expr import SelectorExpr, SelectorValue
    from polisyos.ir.model_layer.types import SelectorOperator
else:
    from polisyos.ir.governance.selector_expr import SelectorExpr, SelectorValue
    from polisyos.ir.model_layer.types import SelectorOperator

MAX_TEMPORAL_FORMULA_DEPTH = 24
MAX_TEMPORAL_FORMULA_NODES = 128
MAX_TEMPORAL_SELECTOR_DEPTH = 16
MAX_TEMPORAL_SELECTOR_NODES = 128


def _preflight_raw_tree(
    value: object,
    *,
    label: str,
    depth_limit: int,
    node_limit: int,
    selector: bool = False,
) -> None:
    """Refuse oversized or cyclic input before recursive model parsing."""
    pending: list[tuple[object, int, bool]] = [(value, 1, False)]
    active: set[int] = set()
    nodes = 0
    while pending:
        node, depth, leaving = pending.pop()
        if not isinstance(node, (Mapping, KernelModel)):
            continue  # The typed parser reports malformed or missing children.
        identity = id(node)
        if leaving:
            active.remove(identity)
            continue
        if identity in active:
            raise ValueError(f"{label} contains a cycle")
        active.add(identity)
        pending.append((node, depth, True))
        nodes += 1
        if depth > depth_limit:
            if selector:
                raise ValueError(
                    f"Selector depth {depth} in temporal atom selector exceeds limit "
                    f"{depth_limit} (at least this depth)"
                )
            raise ValueError(
                f"temporal formula depth {depth} exceeds limit {depth_limit} (at least this depth)"
            )
        if nodes > node_limit:
            if selector:
                raise ValueError(
                    f"Selector nodes {nodes} in temporal atom selector exceeds limit "
                    f"{node_limit} (at least this many nodes)"
                )
            raise ValueError(
                f"temporal formula nodes {nodes} exceeds limit {node_limit} "
                "(at least this many nodes)"
            )
        get = node.get if isinstance(node, Mapping) else partial(getattr, node)
        kind = get("kind", None)
        if not isinstance(kind, str):
            continue
        kind = str(kind)
        if not selector and kind == "atom":
            selected = get("selector", None)
            if selected is not None:
                _preflight_raw_tree(
                    selected,
                    label="Selector",
                    depth_limit=MAX_TEMPORAL_SELECTOR_DEPTH,
                    node_limit=MAX_TEMPORAL_SELECTOR_NODES,
                    selector=True,
                )
        child_nodes: tuple[object, ...] | list[object] = ()
        if kind in {"all_of", "any_of"}:
            clauses = get("clauses", None)
            if isinstance(clauses, (tuple, list)):
                if len(clauses) > node_limit - nodes:
                    if selector:
                        raise ValueError(
                            f"Selector nodes {node_limit + 1} in temporal atom selector exceeds "
                            f"limit {node_limit} (at least this many nodes)"
                        )
                    raise ValueError(
                        f"temporal formula nodes {node_limit + 1} exceeds limit {node_limit} "
                        "(at least this many nodes)"
                    )
                child_nodes = clauses
        elif kind in ({"not", "quantifier", "temporal"} if selector else {"not", "unary", "path"}):
            child_nodes = (get("clause", None),)
        elif selector and kind == "aggregate":
            child_nodes = (get("where", None),)
        elif not selector and kind == "binary":
            child_nodes = (get("left", None), get("right", None))
        elif not selector and kind == "bounded":
            child_nodes = (
                (get("left", None), get("right", None))
                if get("operator", None) == "until"
                else (get("clause", None),)
            )
        pending.extend((child, depth + 1, False) for child in reversed(child_nodes))


class TemporalLogicFamily(str, Enum):
    """Supported temporal-logic subsets for policy/compliance contracts."""

    LTL = "ltl"
    CTL = "ctl"
    MTL = "mtl"


class TemporalExecutionSemantics(str, Enum):
    """Execution semantics expected by the runtime or compliance checker."""

    FINITE_TRACE = "finite_trace"
    BRANCHING_TREE = "branching_tree"
    WINDOWED_TRACE = "windowed_trace"


class TemporalEvaluationScope(str, Enum):
    """Where a temporal constraint is expected to be evaluated."""

    POLICY_SIMULATION = "policy_simulation"
    COMPLIANCE_TRACE = "compliance_trace"
    BRANCHING_FORECAST = "branching_forecast"


class TemporalTimeDomain(str, Enum):
    """Clock used by temporal-policy evaluation."""

    STEP = "step"
    EVENT_TIME = "event_time"


class TemporalUnaryOperator(str, Enum):
    """Unary operators used across LTL/MTL subsets."""

    NOT = "not"
    NEXT = "next"
    EVENTUALLY = "eventually"
    ALWAYS = "always"


class TemporalBinaryOperator(str, Enum):
    """Binary operators used across temporal-logic subsets."""

    IMPLIES = "implies"
    UNTIL = "until"
    RELEASE = "release"


class TemporalPathQuantifier(str, Enum):
    """CTL path quantifiers."""

    FOR_ALL_PATHS = "for_all_paths"
    EXISTS_PATH = "exists_path"


class TemporalAtom(KernelModel):
    """Atomic temporal proposition backed by selector or metric comparison."""

    kind: Literal["atom"] = "atom"
    proposition_id: str | None = Field(None, pattern=ID_PATTERN)
    selector: SelectorExpr | None = None
    metric_path: str | None = None
    operator: SelectorOperator | None = None
    value: SelectorValue | None = None
    description: str | None = Field(None, max_length=240)

    @model_validator(mode="before")
    @classmethod
    def _preflight_selector(cls, value: object) -> object:
        """Reject oversized raw selectors before recursive model construction."""
        if isinstance(value, Mapping) and value.get("selector") is not None:
            _preflight_raw_tree(
                value["selector"],
                label="Selector",
                depth_limit=MAX_TEMPORAL_SELECTOR_DEPTH,
                node_limit=MAX_TEMPORAL_SELECTOR_NODES,
                selector=True,
            )
        return value

    @model_validator(mode="after")
    def validate_atom(self) -> TemporalAtom:
        if self.proposition_id is None and self.selector is None and self.metric_path is None:
            raise ValueError("temporal atom requires proposition_id, selector, or metric_path")
        if self.selector is not None:
            validate_selector_expr(
                self.selector,
                label="temporal atom selector",
                max_depth=MAX_TEMPORAL_SELECTOR_DEPTH,
                max_nodes=MAX_TEMPORAL_SELECTOR_NODES,
            )
        if self.metric_path is None:
            if self.operator is not None or self.value is not None:
                raise ValueError("metric operator/value are only allowed when metric_path is set")
            return self
        ensure_non_empty_dotted_path(
            self.metric_path,
            field_name="metric_path",
            max_depth=8,
        )
        if self.operator is None or self.value is None:
            raise ValueError("metric_path atoms require operator and value")
        validate_selector_predicate_shape(
            field=self.metric_path,
            operator=self.operator,
            value=self.value,
        )
        return self


class TemporalNot(KernelModel):
    """Boolean negation over a temporal formula."""

    kind: Literal["not"] = "not"
    clause: TemporalLogicExpr


class TemporalAll(KernelModel):
    """Conjunction over temporal clauses."""

    kind: Literal["all_of"] = "all_of"
    clauses: list[TemporalLogicExpr] = Field(..., min_length=1, max_length=32)


class TemporalAny(KernelModel):
    """Disjunction over temporal clauses."""

    kind: Literal["any_of"] = "any_of"
    clauses: list[TemporalLogicExpr] = Field(..., min_length=1, max_length=32)


class TemporalUnaryFormula(KernelModel):
    """Unary temporal operator application."""

    kind: Literal["unary"] = "unary"
    operator: TemporalUnaryOperator
    clause: TemporalLogicExpr


class TemporalBinaryFormula(KernelModel):
    """Binary temporal operator application."""

    kind: Literal["binary"] = "binary"
    operator: TemporalBinaryOperator
    left: TemporalLogicExpr
    right: TemporalLogicExpr


class TemporalBoundedFormula(KernelModel):
    """MTL bounded temporal operator application."""

    kind: Literal["bounded"] = "bounded"
    operator: Literal["eventually", "always", "until"]
    lower_bound: Annotated[int, Field(ge=0)] = 0
    upper_bound: Annotated[int, Field(ge=0)]
    clause: TemporalLogicExpr | None = None
    left: TemporalLogicExpr | None = None
    right: TemporalLogicExpr | None = None

    @model_validator(mode="after")
    def validate_bounded_shape(self) -> TemporalBoundedFormula:
        if self.upper_bound < self.lower_bound:
            raise ValueError("upper_bound must be >= lower_bound")
        if self.operator == "until":
            if self.left is None or self.right is None:
                raise ValueError("bounded until requires left and right clauses")
            if self.clause is not None:
                raise ValueError("bounded until does not allow clause")
            return self
        if self.clause is None:
            raise ValueError(f"bounded {self.operator} requires clause")
        if self.left is not None or self.right is not None:
            raise ValueError(f"bounded {self.operator} only allows the clause field")
        return self


class TemporalPathFormula(KernelModel):
    """CTL path quantifier over a temporal formula."""

    kind: Literal["path"] = "path"
    quantifier: TemporalPathQuantifier
    clause: TemporalLogicExpr


TemporalLogicExpr = Annotated[
    TemporalAtom
    | TemporalNot
    | TemporalAll
    | TemporalAny
    | TemporalUnaryFormula
    | TemporalBinaryFormula
    | TemporalBoundedFormula
    | TemporalPathFormula,
    Field(discriminator="kind"),
]


class TemporalPolicyConstraint(KernelModel):
    """Versioned temporal constraint with explicit execution semantics."""

    schema_version: str = Field("1.0", pattern=r"^\d+\.\d+$")
    constraint_id: str = Field(..., pattern=ID_PATTERN)
    logic_family: TemporalLogicFamily
    execution_semantics: TemporalExecutionSemantics
    evaluation_scope: TemporalEvaluationScope
    time_domain: TemporalTimeDomain = TemporalTimeDomain.STEP
    clock_field: str | None = None
    formula: TemporalLogicExpr
    finite_horizon: Annotated[int, Field(ge=1)] | None = None
    notes: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="before")
    @classmethod
    def _preflight_formula(cls, value: object) -> object:
        """Bound raw formula construction using the same versioned v1 limits."""
        if isinstance(value, Mapping) and value.get("formula") is not None:
            _preflight_raw_tree(
                value["formula"],
                label="temporal formula",
                depth_limit=MAX_TEMPORAL_FORMULA_DEPTH,
                node_limit=MAX_TEMPORAL_FORMULA_NODES,
            )
        return value

    @model_validator(mode="after")
    def validate_constraint(self) -> TemporalPolicyConstraint:
        expected_semantics = {
            TemporalLogicFamily.LTL: TemporalExecutionSemantics.FINITE_TRACE,
            TemporalLogicFamily.CTL: TemporalExecutionSemantics.BRANCHING_TREE,
            TemporalLogicFamily.MTL: TemporalExecutionSemantics.WINDOWED_TRACE,
        }[self.logic_family]
        if self.execution_semantics is not expected_semantics:
            raise ValueError("execution_semantics does not match logic_family policy")
        if self.logic_family is TemporalLogicFamily.CTL:
            if self.evaluation_scope is not TemporalEvaluationScope.BRANCHING_FORECAST:
                raise ValueError("CTL constraints require branching_forecast evaluation_scope")
        elif self.evaluation_scope is TemporalEvaluationScope.BRANCHING_FORECAST:
            raise ValueError(
                "branching_forecast evaluation_scope is only valid for CTL constraints"
            )
        if self.time_domain is TemporalTimeDomain.EVENT_TIME:
            if self.clock_field is None:
                raise ValueError("clock_field is required for event_time constraints")
            ensure_non_empty_dotted_path(
                self.clock_field,
                field_name="clock_field",
                max_depth=8,
            )
        elif self.clock_field is not None:
            raise ValueError("clock_field is only valid for event_time constraints")

        depth, nodes, path_nodes = _temporal_formula_stats(self.formula)
        if depth > MAX_TEMPORAL_FORMULA_DEPTH:
            raise ValueError(
                f"temporal formula depth {depth} exceeds limit {MAX_TEMPORAL_FORMULA_DEPTH}"
            )
        if nodes > MAX_TEMPORAL_FORMULA_NODES:
            raise ValueError(
                f"temporal formula nodes {nodes} exceeds limit {MAX_TEMPORAL_FORMULA_NODES}"
            )
        _validate_formula_family(self.formula, self.logic_family)
        if self.logic_family is TemporalLogicFamily.CTL and path_nodes == 0:
            raise ValueError("CTL constraints require at least one path quantifier")
        if self.logic_family is TemporalLogicFamily.MTL and self.finite_horizon is None:
            raise ValueError("MTL constraints require finite_horizon")
        return self


def _temporal_formula_stats(node: TemporalLogicExpr | None) -> tuple[int, int, int]:
    pending: list[tuple[TemporalLogicExpr | None, int, bool]] = [(node, 1, False)]
    active: set[int] = set()
    max_depth = nodes = paths = 0
    while pending:
        current, depth, leaving = pending.pop()
        if current is not None:
            identity = id(current)
            if leaving:
                active.remove(identity)
                continue
            if identity in active:
                raise ValueError("temporal formula contains a cycle")
            active.add(identity)
            pending.append((current, depth, True))
        max_depth = max(max_depth, depth)
        nodes += 1
        if isinstance(current, TemporalPathFormula):
            paths += 1
        pending.extend((child, depth + 1, False) for child in reversed(_formula_children(current)))
    return max_depth, nodes, paths


def _formula_children(node: TemporalLogicExpr | None) -> tuple[TemporalLogicExpr | None, ...]:
    if node is None or isinstance(node, TemporalAtom):
        return ()
    if isinstance(node, (TemporalNot, TemporalUnaryFormula, TemporalPathFormula)):
        return (node.clause,)
    if isinstance(node, (TemporalAll, TemporalAny)):
        return tuple(node.clauses)
    if isinstance(node, TemporalBinaryFormula):
        return (node.left, node.right)
    if isinstance(node, TemporalBoundedFormula):
        return (node.left, node.right) if node.operator == "until" else (node.clause,)
    assert_never(node)


def _validate_formula_family(
    node: TemporalLogicExpr | None,
    family: TemporalLogicFamily,
) -> None:
    pending = [node]
    while pending:
        current = pending.pop()
        if isinstance(current, TemporalBoundedFormula) and family is not TemporalLogicFamily.MTL:
            raise ValueError("bounded temporal operators are only allowed for MTL")
        if isinstance(current, TemporalPathFormula) and family is not TemporalLogicFamily.CTL:
            raise ValueError("path quantifiers are only allowed for CTL")
        pending.extend(reversed(_formula_children(current)))


__all__ = [
    "TemporalAll",
    "TemporalAny",
    "TemporalAtom",
    "TemporalBinaryFormula",
    "TemporalBinaryOperator",
    "TemporalBoundedFormula",
    "TemporalEvaluationScope",
    "TemporalExecutionSemantics",
    "TemporalLogicExpr",
    "TemporalLogicFamily",
    "TemporalNot",
    "TemporalPathFormula",
    "TemporalPathQuantifier",
    "TemporalPolicyConstraint",
    "TemporalTimeDomain",
    "TemporalUnaryFormula",
    "TemporalUnaryOperator",
]
