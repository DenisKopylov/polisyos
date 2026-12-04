"""Bounded health-signal readout for the reviewer Cycle Board."""

from __future__ import annotations

import json
import re
from hashlib import sha256
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from polisyos.runtime.http.services.export_replay import (
    EXPORT_REPLAY_QUERY_PARAMETER,
    build_export_replay_address,
    hash_export_projection,
)
from polisyos.runtime.quality.proving_ground.health_metric_governance import (
    G8_CANONICAL_METRIC_IDS,
    build_g8_health_metric_registry,
)

_G1_REPORT = Path("architecture/policy_design_case/layer3_g1_search_recall_freshness.json")
_G1_SCHEMA = "policyos.policy_design_case.layer3_g1_substrate_grounding.v1"
_G1_RULE = "policyos.layer3.g1.substrate_grounding_search.v1"
_RECALL_METRIC = "search-recall@known-seeds+index-staleness"
_RULE_VERSION: Final = "policyos.runtime.cycle_board_health.v1"
_STABLE_ADDRESS = "/api/v1/exports/governed-projections/cycle-board-health"
_AUTHORITATIVE_FOR: Final = ("stored_g1_report_readout",)
_MAY_NOT_USE_FOR: Final = (
    "campaign_qualification",
    "source_verification",
    "current_index_freshness",
    "search_ceiling",
    "domain_ceiling",
    "causal_interpretation",
    "closeout_authority",
    "publication_authority",
)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CycleBoardHealthSignal(_Strict):
    """One descriptive owner signal with explicit missingness and source."""

    metric_id: str
    owner: str
    status: Literal["reported", "not_established"]
    value: float | None = None
    numerator: int | None = Field(default=None, ge=0)
    denominator: int | None = Field(default=None, ge=1)
    window_start: str | None = None
    window_end: str | None = None
    source_refs: tuple[str, ...] = ()
    uncertainty: str = "not_established"
    reason: str | None = None

    @model_validator(mode="after")
    def _measurement_is_consistent(self) -> CycleBoardHealthSignal:
        if self.status == "not_established":
            if any(value is not None for value in (self.value, self.numerator, self.denominator)):
                raise ValueError("unestablished signal cannot contain a measurement")
        elif (
            self.value is None
            or self.numerator is None
            or self.denominator is None
            or self.numerator > self.denominator
            or not self.source_refs
        ):
            raise ValueError("reported signal requires source-bound numerator and denominator")
        elif self.metric_id != _RECALL_METRIC:
            raise ValueError("only known-seed recall can carry a reported measurement")
        elif self.value != self.numerator / self.denominator:
            raise ValueError("recall value must match its known-seed counts")
        return self


class CycleBoardHealthProjection(_Strict):
    """Descriptive G8 health signals, without a campaign qualification claim."""

    schema_version: Literal["policyos.runtime.cycle_board_health.v1"] = _RULE_VERSION
    projection_rule_version: Literal["policyos.runtime.cycle_board_health.v1"] = _RULE_VERSION
    source_dependency_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    projection_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    replay_address: str
    status: Literal["not_established"] = "not_established"
    campaign: None = None
    observation_scope: Literal["operator_global_stored_g1_probe"] = (
        "operator_global_stored_g1_probe"
    )
    source_verification: Literal["not_established"] = "not_established"
    current_index_freshness: Literal["not_established"] = "not_established"
    authoritative_for: tuple[Literal["stored_g1_report_readout"]]
    may_not_use_for: tuple[
        Literal["campaign_qualification"],
        Literal["source_verification"],
        Literal["current_index_freshness"],
        Literal["search_ceiling"],
        Literal["domain_ceiling"],
        Literal["causal_interpretation"],
        Literal["closeout_authority"],
        Literal["publication_authority"],
    ]
    signals: tuple[CycleBoardHealthSignal, ...]
    search_ceiling: Literal["not_established"] = "not_established"
    causal_interpretation: Literal["not_established"] = "not_established"

    @model_validator(mode="after")
    def _includes_all_governed_metrics(self) -> CycleBoardHealthProjection:
        if sorted(signal.metric_id for signal in self.signals) != sorted(G8_CANONICAL_METRIC_IDS):
            raise ValueError("projection must include each canonical G8 metric once")
        return self


def _stored_g1_recall(
    root: Path, owner: str
) -> tuple[CycleBoardHealthSignal | None, str | None, str | None]:
    """Read a stored G1 seed result as a bounded observation, not campaign proof."""
    path = root / _G1_REPORT
    try:
        if not path.resolve().is_relative_to(root.resolve()):
            return None, "g1_probe_invalid", None
        source_bytes = path.read_bytes()
    except FileNotFoundError:
        return None, None, None
    except (OSError, RuntimeError):
        return None, "g1_probe_invalid", None
    source_hash = f"sha256:{sha256(source_bytes).hexdigest()}"
    try:
        payload = json.loads(source_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, "g1_probe_invalid", source_hash
    if not isinstance(payload, dict):
        return None, "g1_probe_invalid", source_hash
    if payload.get("schema_version") != _G1_SCHEMA or payload.get("rule_version") != _G1_RULE:
        return None, "g1_probe_invalid", source_hash

    # The owner contract validates the exact stored measurement before this surface reads it.
    from polisyos.runtime.quality.proving_ground.substrate_grounding_search import (
        L1_DCAT_PATH,
        L1_DCAT_REF,
        Layer3G1SearchRecallFreshnessReport,
    )

    try:
        report = Layer3G1SearchRecallFreshnessReport.model_validate(
            payload.get("search_recall_freshness")
        )
    except ValidationError:
        return None, "g1_probe_invalid", source_hash
    known = set(report.known_groundable_seed_refs)
    missed = set(report.missed_seed_refs)
    query_refs = tuple(
        ref
        for ref in report.query_trace_refs
        if re.fullmatch(r"g1-query-trace:l1-dcat:[0-9a-f]{64}", ref)
    )
    if (
        not known
        or len(known) != len(report.known_groundable_seed_refs)
        or len(missed) != len(report.missed_seed_refs)
        or not missed.issubset(known)
        or not query_refs
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", report.corpus_snapshot_hash)
        or report.measurement_provenance != "l1_dcat_query"
        or report.source_request_kind != "runtime_l1_dcat_probe"
        or report.corpus_kind != "canonical"
        or report.canonical_corpus_path != L1_DCAT_PATH.as_posix()
        or report.configured_store_path != L1_DCAT_PATH.as_posix()
        or report.corpus_ref != L1_DCAT_REF
        or report.search_recall_status != ("fail" if missed else "pass")
        or (
            not missed
            and (report.alias_graph_status != "ready" or not report.resolved_corpus_row_refs)
        )
        or (report.index_freshness_status == "fail") != bool(report.stale_index_refs)
    ):
        return None, "g1_probe_invalid", source_hash
    numerator = len(known) - len(missed)
    denominator = len(known)
    stale = report.index_freshness_status == "fail"
    if missed and stale:
        reason = "g1_probe_miss_and_stale"
    elif missed:
        reason = "g1_probe_miss"
    elif stale:
        reason = "g1_probe_stale"
    else:
        reason = "g1_probe_scope_only"
    signal = CycleBoardHealthSignal(
        metric_id=_RECALL_METRIC,
        owner=owner,
        status="reported",
        value=numerator / denominator,
        numerator=numerator,
        denominator=denominator,
        source_refs=(
            f"repo://{_G1_REPORT.as_posix()}",
            source_hash,
            report.corpus_snapshot_hash,
            *query_refs,
        ),
        uncertainty="bounded_seed_probe_not_campaign",
        reason=reason,
    )
    return signal, None, source_hash


def build_cycle_board_health(root: Path | None) -> CycleBoardHealthProjection:
    """Expose G8 definitions and any bounded stored G1 recall observation.

    Campaign-level V2/V3 binding and current index freshness remain unestablished.
    """
    registry = build_g8_health_metric_registry()
    recall_owner = next(
        entry.owner for entry in registry.entries if entry.metric_id == _RECALL_METRIC
    )
    recall, invalid_reason, source_hash = (
        _stored_g1_recall(root, recall_owner) if root is not None else (None, None, None)
    )
    signals = tuple(
        recall
        if entry.metric_id == _RECALL_METRIC and recall is not None
        else CycleBoardHealthSignal(
            metric_id=entry.metric_id,
            owner=entry.owner,
            status="not_established",
            source_refs=(
                (entry.source_ledger_ref, source_hash)
                if entry.metric_id == _RECALL_METRIC and source_hash
                else (entry.source_ledger_ref,)
            ),
            reason=(
                invalid_reason
                if entry.metric_id == _RECALL_METRIC and invalid_reason
                else "campaign_measurement_not_established"
            ),
        )
        for entry in registry.entries
    )
    ceiling: Literal["not_established"] = "not_established"
    source_dependency_hash = hash_export_projection(
        {
            "registry": registry,
            "signals": tuple(
                {"metric_id": signal.metric_id, "sources": signal.source_refs} for signal in signals
            ),
        }
    )
    projection_hash = hash_export_projection(
        {
            "schema_version": _RULE_VERSION,
            "projection_rule_version": _RULE_VERSION,
            "source_dependency_hash": source_dependency_hash,
            "status": "not_established",
            "signals": signals,
            "search_ceiling": ceiling,
            "campaign": None,
            "observation_scope": "operator_global_stored_g1_probe",
            "source_verification": "not_established",
            "current_index_freshness": "not_established",
            "authoritative_for": _AUTHORITATIVE_FOR,
            "may_not_use_for": _MAY_NOT_USE_FOR,
            "causal_interpretation": "not_established",
        }
    )
    return CycleBoardHealthProjection(
        authoritative_for=_AUTHORITATIVE_FOR,
        may_not_use_for=_MAY_NOT_USE_FOR,
        signals=signals,
        search_ceiling=ceiling,
        source_dependency_hash=source_dependency_hash,
        projection_hash=projection_hash,
        replay_address=build_export_replay_address(
            _STABLE_ADDRESS, {EXPORT_REPLAY_QUERY_PARAMETER: projection_hash}
        ),
    )
