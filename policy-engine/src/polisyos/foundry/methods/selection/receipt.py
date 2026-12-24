"""Frozen method-selection receipt models for persisted N6 history reads."""

from __future__ import annotations

import hashlib
import json
import math
from importlib.util import find_spec
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from polisyos.common import serialization

if TYPE_CHECKING:
    from collections.abc import Mapping


# Historical N6 exports intentionally carry only the receipt leaf and serializer.
# An installed but broken contract package must fail its import, never fall back.
_HAS_PRECONDITION_MODELS = find_spec("polisyos.core") is not None
if TYPE_CHECKING or _HAS_PRECONDITION_MODELS:
    from polisyos.core.contracts import MethodPreconditionOutcome, MethodPreconditionSpec

    _Specs = tuple[MethodPreconditionSpec, ...]
    _Outcomes = tuple[MethodPreconditionOutcome, ...]
else:
    _Specs = tuple[()]
    _Outcomes = tuple[()]


class MethodSelectionAlternative(BaseModel):
    """One registry-resolved row from a real Foundry method-selection trace."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rank: int = Field(ge=1)
    method_fqn: str = Field(min_length=1)
    method_family: str = Field(min_length=1)
    data_modalities: tuple[str, ...] = ()
    advisor_score: float | None = None
    truthfulness_depth: int | None = None
    selected: bool = False
    loss_reasons: tuple[str, ...] = ()

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        result = handler(self)
        if self.truthfulness_depth is None:
            result.pop("truthfulness_depth", None)
        return result


class MethodSelectionDisposition(BaseModel):
    """Eligibility of a value owner before advisor ranking and top-k."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    method_fqn: str = Field(min_length=1)
    disposition: Literal["eligible", "excluded"]
    reasons: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_reasons(self) -> MethodSelectionDisposition:
        if (self.disposition == "excluded") != bool(self.reasons):
            raise ValueError("value_method_selection_disposition_reasons_incoherent")
        return self


class MethodSelectionReceipt(BaseModel):
    """Content-bound proof emitted from the canonical Foundry selection owner."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[
        "policyos.foundry.method_selection_receipt.v2",
        "policyos.foundry.method_selection_receipt.v3",
        "policyos.foundry.method_selection_receipt.v4",
    ] = "policyos.foundry.method_selection_receipt.v2"
    selection_authority: Literal[
        "foundry_registry_advisor",
        "requested_registry_method",
    ]
    selected_method_fqn: str = Field(min_length=1)
    ranked_alternatives: tuple[MethodSelectionAlternative, ...] = Field(min_length=1)
    denominator: tuple[str, ...] = Field(min_length=1)
    discovery_scope: Literal["registry_snapshot", "bound_discovery"] | None = None
    member_dispositions: tuple[MethodSelectionDisposition, ...] = ()
    selection_context_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    method_catalog_hash: str | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    selected_method_signature_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    selected_method_preconditions: _Specs = ()
    selected_precondition_outcomes: _Outcomes = ()

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        result = handler(self)
        if self.schema_version.endswith(".v2"):
            result.pop("discovery_scope", None)
            result.pop("member_dispositions", None)
        if not self.schema_version.endswith(".v4"):
            result.pop("method_catalog_hash", None)
            result.pop("selected_method_signature_digest", None)
            result.pop("selected_method_preconditions", None)
            result.pop("selected_precondition_outcomes", None)
        return result

    @model_validator(mode="after")
    def _verify_selection_trace(self) -> MethodSelectionReceipt:
        if self.schema_version.endswith(".v4") and not _HAS_PRECONDITION_MODELS:
            raise ValueError("value_method_selection_precondition_contracts_unavailable")
        if self.schema_version.endswith(".v2"):
            if {
                "discovery_scope",
                "member_dispositions",
                "method_catalog_hash",
                "selected_method_signature_digest",
                "selected_method_preconditions",
                "selected_precondition_outcomes",
            } & self.model_fields_set or any(
                "truthfulness_depth" in row.model_fields_set for row in self.ranked_alternatives
            ):
                raise ValueError("value_method_selection_v2_extra_fields")
        canonical_denominator = tuple(sorted(set(self.denominator)))
        if self.denominator != canonical_denominator:
            raise ValueError("value_method_selection_denominator_not_canonical")
        if self.selected_method_fqn not in self.denominator:
            raise ValueError("value_method_selection_outside_registry_denominator")
        selected_trace_fqns = {row.method_fqn for row in self.ranked_alternatives}
        content_hash_matches = self.content_hash == _method_selection_receipt_content_hash(
            serialization.artifact_self_identity_projection(self)
        )
        if (
            self.selection_authority == "foundry_registry_advisor"
            and not content_hash_matches
            and self.selected_method_fqn in selected_trace_fqns
            and any(row.method_fqn not in self.denominator for row in self.ranked_alternatives)
        ):
            raise ValueError("value_method_selection_fixed_default")
        if any(row.method_fqn not in self.denominator for row in self.ranked_alternatives):
            raise ValueError("value_method_selection_trace_outside_denominator")
        selected_rows = tuple(row for row in self.ranked_alternatives if row.selected)
        if len(selected_rows) != 1 or selected_rows[0].method_fqn != self.selected_method_fqn:
            raise ValueError("value_method_selection_receipt_incoherent")
        methods = tuple(row.method_fqn for row in self.ranked_alternatives)
        if len(methods) != len(set(methods)):
            raise ValueError("value_method_selection_trace_duplicate_method")
        expected_ranks = tuple(range(1, len(self.ranked_alternatives) + 1))
        if tuple(row.rank for row in self.ranked_alternatives) != expected_ranks:
            raise ValueError("value_method_selection_trace_rank_drift")
        if self.selection_authority == "foundry_registry_advisor" and any(
            row.advisor_score is None for row in self.ranked_alternatives
        ):
            raise ValueError("value_method_selection_trace_score_missing")
        if any(
            row.advisor_score is not None and not math.isfinite(row.advisor_score)
            for row in self.ranked_alternatives
        ):
            raise ValueError("value_method_selection_trace_non_finite_score")
        if self.schema_version.endswith(".v3") or self.schema_version.endswith(".v4"):
            if self.discovery_scope is None:
                raise ValueError("value_method_selection_discovery_scope_missing")
            members = tuple(row.method_fqn for row in self.member_dispositions)
            if members != self.denominator:
                raise ValueError("value_method_selection_disposition_denominator_mismatch")
            eligible = {
                row.method_fqn for row in self.member_dispositions if row.disposition == "eligible"
            }
            if any(row.method_fqn not in eligible for row in self.ranked_alternatives):
                raise ValueError("value_method_selection_ranked_ineligible_member")
            if any(row.truthfulness_depth is None for row in self.ranked_alternatives):
                raise ValueError("value_method_selection_trace_depth_missing")
        if self.schema_version.endswith(".v3"):
            if {
                "method_catalog_hash",
                "selected_method_signature_digest",
                "selected_method_preconditions",
                "selected_precondition_outcomes",
            } & self.model_fields_set:
                raise ValueError("value_method_selection_v3_extra_fields")
        if self.schema_version.endswith(".v4"):
            if self.method_catalog_hash is None or self.selected_method_signature_digest is None:
                raise ValueError("value_method_selection_v4_binding_missing")
            selected_version = self.selected_method_fqn.rsplit("@", 1)[-1]
            specs = tuple(
                sorted(
                    self.selected_method_preconditions,
                    key=lambda row: (row.requirement_id, row.version),
                )
            )
            outcomes = tuple(
                sorted(
                    self.selected_precondition_outcomes,
                    key=lambda row: (row.requirement_id, row.requirement_version),
                )
            )
            if (
                specs != self.selected_method_preconditions
                or outcomes != self.selected_precondition_outcomes
            ):
                raise ValueError("value_method_selection_preconditions_not_canonical")
            spec_keys = tuple((row.requirement_id, row.version) for row in specs)
            outcome_keys = tuple((row.requirement_id, row.requirement_version) for row in outcomes)
            if spec_keys != outcome_keys:
                raise ValueError("value_method_selection_precondition_outcome_coverage_mismatch")
            if any(
                row.method_fqn != self.selected_method_fqn
                or row.method_version != selected_version
                or row.method_signature_digest != self.selected_method_signature_digest
                for row in outcomes
            ):
                raise ValueError("value_method_selection_precondition_method_binding_mismatch")
            if any(row.status != "unknown" for row in outcomes):
                raise ValueError("value_method_selection_resolved_precondition_not_reconciled")
        payload = serialization.artifact_self_identity_projection(self)
        if self.content_hash != _method_selection_receipt_content_hash(payload):
            raise ValueError("value_method_selection_receipt_content_hash_mismatch")
        return self

    @property
    def method_preconditions_ready(self) -> bool:
        """Return whether every declared method precondition has reconciled evidence."""
        return all(row.status == "satisfied" for row in self.selected_precondition_outcomes)

    def verify_selection_context(
        self,
        expected_selection_context_hash: str,
    ) -> MethodSelectionReceipt:
        """Verify that this receipt belongs to a recomputed selector context.

        Args:
            expected_selection_context_hash: Canonical hash recomputed from live selector inputs.

        Returns:
            This validated receipt.

        Raises:
            ValueError: If the receipt was produced for another selector context.
        """

        if self.selection_context_hash != expected_selection_context_hash:
            raise ValueError("value_method_selection_context_hash_mismatch")
        return self


# Preserve the module.qualname owners frozen by existing N6 records. The
# model schemas are built in this lightweight module before retaining the
# historical public identity. advisor.py re-exports these exact objects.
MethodSelectionAlternative.__module__ = "polisyos.foundry.methods.selection.advisor"
MethodSelectionReceipt.__module__ = "polisyos.foundry.methods.selection.advisor"


def _method_selection_receipt_content_hash(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"
