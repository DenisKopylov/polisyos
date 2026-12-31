"""Runtime protocol types for Scientist nodes, outcomes, and state contracts."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.components import ComponentMetadata
from polisyos.core.contracts.skip_blockers import SkippedNodeBlocker
from polisyos.scientist.orchestration.engine.errors import ErrorCategory as _ErrorCategory
from polisyos.scientist.orchestration.engine.state import ExperimentState

if TYPE_CHECKING:
    from polisyos.data_forge.read_api.academic import PreparedSKGRead
    from polisyos.scientist.orchestration.engine.context import ExecutionContext

NodeStatus = Literal["ok", "skip", "fail"]


class NodeError(BaseModel):
    """Node error exception."""

    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    category: _ErrorCategory | None = Field(default=None, exclude_if=lambda value: value is None)
    details: dict[str, Any] = Field(
        default_factory=dict,
        description="Diagnostic details; persisted reports apply the CAS canonical profile.",
    )

    @classmethod
    def for_timeout(
        cls,
        *,
        message: str,
        timeout_s: float | None,
        code: str = "node.timeout",
    ) -> NodeError:
        """Build a timeout error with its exact binary64 threshold in seconds.

        The hexadecimal representation round-trips to the same Python float
        without admitting a JSON float into the strict workflow-report profile.
        """
        details = (
            {"timeout_seconds_binary64_hex": float(timeout_s).hex()}
            if timeout_s is not None
            else {}
        )
        return cls(code=code, message=message, details=details)


class NodeEvent(BaseModel):
    """Structured node event emitted for tracing, diagnostics, and operator-facing logs."""

    model_config = ConfigDict(extra="forbid")

    level: Literal["debug", "info", "warn", "error"] = "info"
    code: str | None = None
    message: str
    attrs: dict[str, str | int | bool] = Field(default_factory=dict)


class NodeOutcome(BaseModel):
    """Node outcome public type."""

    model_config = ConfigDict(extra="forbid")

    status: NodeStatus
    state: ExperimentState
    artifacts: list[ArtifactRef] = Field(default_factory=list)
    events: list[NodeEvent] = Field(default_factory=list)
    error: NodeError | None = None
    skip_blocker: SkippedNodeBlocker | None = None

    @model_validator(mode="after")
    def _validate_error(self) -> NodeOutcome:
        if self.status == "fail" and self.error is None:
            raise ValueError("NodeOutcome.error must be set when status=fail")
        if self.status != "fail" and self.error is not None:
            raise ValueError("NodeOutcome.error must be null unless status=fail")
        if self.status != "skip" and self.skip_blocker is not None:
            raise ValueError("NodeOutcome.skip_blocker must be null unless status=skip")
        return self


class NodeSpec(BaseModel):
    """Declarative node contract that tells the DAG runtime what state a node touches."""

    model_config = ConfigDict(extra="forbid")

    metadata: ComponentMetadata
    state_reads: list[str] = Field(default_factory=list)
    state_writes: list[str] = Field(default_factory=list)
    produces: list[str] = Field(default_factory=list, description="Logical artifact keys")


class NodeInputCondition(BaseModel):
    """One declared state predicate that activates a conditional input obligation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str = Field(min_length=1)
    operator: Literal["present", "equals"]
    value: str | int | bool | None = None

    def matches(self, facts: Mapping[str, Any]) -> bool:
        """Match declared inputs without Python's bool/integer coercion."""
        value = facts.get(self.path)
        if self.operator == "present":
            return value is not None
        return type(value) is type(self.value) and value == self.value

    @model_validator(mode="after")
    def _validate_condition(self) -> NodeInputCondition:
        parts = self.path.split(".")
        if any(not part for part in parts) or parts[0] not in ExperimentState.model_fields:
            raise ValueError("input_contract_state_path_invalid")
        if self.operator == "present" and self.value is not None:
            raise ValueError("input_contract_presence_condition_has_value")
        if self.operator == "equals" and self.value is None:
            raise ValueError("input_contract_equality_condition_requires_value")
        return self


class NodeInputRule(BaseModel):
    """Presence and nullability of one explicitly declared state read.

    Paths use the engine's finite model/dict/list lookup grammar. Numeric dict
    keys remain strings; a numeric segment selects an index only inside a list.
    The rule does not turn an arbitrary JSON mapping into an artifact reference.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str = Field(min_length=1)
    availability: Literal["required", "optional"] = "required"
    allow_null: bool = False
    required_when: tuple[NodeInputCondition, ...] = Field(
        default_factory=tuple,
        exclude_if=lambda value: not value,
    )

    def accepts_presence(self, facts: Mapping[str, Any]) -> bool:
        """Check presence and nullability independently of artifact availability."""
        activated = bool(self.required_when) and all(
            condition.matches(facts) for condition in self.required_when
        )
        if self.path not in facts:
            return self.availability == "optional" and not activated
        if facts[self.path] is None:
            return self.allow_null and not activated
        return True

    @model_validator(mode="after")
    def _validate_path(self) -> NodeInputRule:
        parts = self.path.split(".")
        if any(not part for part in parts) or parts[0] not in ExperimentState.model_fields:
            raise ValueError("input_contract_state_path_invalid")
        return self


class InputAwareNodeSpec(NodeSpec):
    """Explicit read requirements without changing ordinary NodeSpec bytes."""

    input_rules: tuple[NodeInputRule, ...]

    def read_input_facts(self, state: object) -> dict[str, Any]:
        """Read only declared fields, retaining explicit nulls and omitting absent paths."""
        from polisyos.scientist.orchestration.engine.state_merge import _MISSING, _get_path

        # A frozen spec can still contain mutable read lists or copied rule updates.
        type(self).model_validate(self.model_dump(mode="python", round_trip=True))
        return {
            path: value
            for path in self.state_reads
            if (value := _get_path(state, tuple(path.split(".")))) is not _MISSING
        }

    @model_validator(mode="after")
    def _validate_input_population(self) -> InputAwareNodeSpec:
        paths = [rule.path for rule in self.input_rules]
        if len(paths) != len(set(paths)) or len(self.state_reads) != len(set(self.state_reads)):
            raise ValueError("input_contract_duplicate_path")
        if set(paths) != set(self.state_reads):
            raise ValueError("input_contract_population_mismatch")
        declared_paths = set(self.state_reads)
        if any(
            condition.path not in declared_paths
            for rule in self.input_rules
            for condition in rule.required_when
        ):
            raise ValueError("input_contract_condition_path_not_declared")
        return self


class NodeOutputRule(BaseModel):
    """Availability of a declared output; ordinary outputs remain required."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    output_key: str = Field(min_length=1)
    availability: Literal["required", "owner_verified_refusal"] = "required"
    verifier_rule_ref: str | None = None

    @model_validator(mode="after")
    def _validate_verifier(self) -> NodeOutputRule:
        if self.availability == "owner_verified_refusal" and not self.verifier_rule_ref:
            raise ValueError("conditional_output_verifier_required")
        if self.availability == "required" and self.verifier_rule_ref is not None:
            raise ValueError("required_output_has_no_refusal_verifier")
        return self


class OutputAwareNodeSpec(NodeSpec):
    """Explicit governed output contract without changing ordinary NodeSpec bytes."""

    output_rules: tuple[NodeOutputRule, ...]

    @model_validator(mode="after")
    def _validate_population(self) -> OutputAwareNodeSpec:
        keys = [rule.output_key for rule in self.output_rules]
        if len(keys) != len(set(keys)) or len(self.produces) != len(set(self.produces)):
            raise ValueError("output_contract_duplicate_key")
        if set(keys) != set(self.produces):
            raise ValueError("output_contract_population_mismatch")
        return self


class InputOutputAwareNodeSpec(InputAwareNodeSpec, OutputAwareNodeSpec):
    """Node contract that declares both conditional read obligations and output rules."""


class NodeOutputDisposition(BaseModel):
    """One current positive output or a separate current refusal artifact."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    output_key: str = Field(min_length=1)
    disposition: Literal["produced", "refused"]
    artifact_ref: ArtifactRef


class NodeOutputRefusal(BaseModel):
    """Conditional refusal evidence; this typed object alone grants no admission."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["polisyos.scientist.node_output_refusal.v1"] = (
        "polisyos.scientist.node_output_refusal.v1"
    )
    node_id: str
    output_key: str
    verifier_rule_ref: str
    reason_code: str
    premise_presence: Literal["absent", "present_null", "value"]
    input_state_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    node_spec_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    source_refs: tuple[ArtifactRef, ...]
    premise: dict[str, Any]


class OutputAwareNodeOutcome(NodeOutcome):
    """Current output disposition ledger, separate from positive state ports."""

    outcome_schema_version: Literal["polisyos.scientist.output_aware_node_outcome.v1"] = (
        "polisyos.scientist.output_aware_node_outcome.v1"
    )
    output_dispositions: tuple[NodeOutputDisposition, ...]
    supporting_artifacts: dict[str, ArtifactRef] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_disposition_keys(self) -> OutputAwareNodeOutcome:
        keys = [row.output_key for row in self.output_dispositions]
        if len(keys) != len(set(keys)):
            raise ValueError("output_disposition_duplicate_key")
        return self


def decode_node_outcome(value: object) -> NodeOutcome:
    """Decode a complete outcome without discarding an offered output contract.

    Existing in-memory outcomes retain their identity. Serialized subtype fields
    select strict subtype validation even when another required field is absent,
    null, or malformed. Ordinary outcomes keep their established wire shape.
    """
    if isinstance(value, NodeOutcome):
        return value
    extension_fields = OutputAwareNodeOutcome.model_fields.keys() - NodeOutcome.model_fields.keys()
    if isinstance(value, dict) and extension_fields.intersection(value):
        return OutputAwareNodeOutcome.model_validate(value)
    return NodeOutcome.model_validate(value)


@runtime_checkable
class Node(Protocol):
    """Protocol for executable DAG nodes that declare contracts and return `NodeOutcome`."""

    @property
    def spec(self) -> NodeSpec:  # pragma: no cover - protocol signature
        ...

    def execute(
        self, ctx: ExecutionContext, state: ExperimentState
    ) -> NodeOutcome:  # pragma: no cover - protocol signature
        ...


@runtime_checkable
class CacheInputPreparer(Protocol):
    """Optional pre-cache owner hook for materializing mutable external read inputs."""

    def prepare_cache_input(
        self,
        ctx: ExecutionContext,
        state: ExperimentState,
    ) -> PreparedSKGRead | None:  # pragma: no cover - protocol signature
        ...


@runtime_checkable
class CacheHitValidator(Protocol):
    """Optional consumer hook that rechecks request bindings before cached replay."""

    def validate_cache_hit(
        self,
        ctx: ExecutionContext,
        state: ExperimentState,
        cached_outcome: NodeOutcome,
    ) -> bool:  # pragma: no cover - protocol signature
        ...
