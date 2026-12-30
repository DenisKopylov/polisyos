"""Observed interval availability and coverage for replicated estimator benchmarks."""

from __future__ import annotations

import json
import math
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, TypeAdapter, model_validator

if TYPE_CHECKING:
    from collections.abc import Sequence

    import numpy as np

    from polisyos.foundry.methods.catalog.causal.protocols import HTEObservationalData


class IntervalAttempt(BaseModel):
    """Scoreable interval bounds or the observed reason an attempt could not be scored."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    truth: FiniteFloat | None = None
    lower: FiniteFloat | None = None
    upper: FiniteFloat | None = None
    failure: str | None = None

    @classmethod
    def from_estimate(
        cls, *, truth: float, point: float, lower: float, upper: float, reported: bool
    ) -> IntervalAttempt:
        """Keep a reason for every unavailable or unusable interval."""
        if not math.isfinite(truth):
            return cls(failure="invalid_ground_truth")
        if not math.isfinite(point) or not math.isfinite(point - truth):
            return cls(failure="invalid_point_estimate")
        if not reported:
            return cls(failure="interval_unavailable")
        if not math.isfinite(upper - lower) or lower > upper:
            return cls(failure="invalid_interval")
        return cls(truth=truth, lower=lower, upper=upper)

    @property
    def estimate_available(self) -> bool:
        """Keep estimate availability separate from uncertainty availability."""
        return self.failure in {None, "interval_unavailable", "invalid_interval"}

    @property
    def width(self) -> float | None:
        """Return the width only for a usable interval."""
        if self.failure is not None:
            return None
        if self.lower is None or self.upper is None or self.truth is None:
            raise ValueError("available interval lacks a bound or ground truth")
        width = self.upper - self.lower
        if not math.isfinite(width) or width < 0:
            raise ValueError("available interval has invalid bounds")
        return width

    @property
    def covers(self) -> bool:
        """Recompute a coverage hit from the recorded bounds and ground truth."""
        if self.width is None:
            return False
        if self.lower is None or self.upper is None or self.truth is None:
            raise ValueError("available interval lacks a bound or ground truth")
        return self.lower <= self.truth <= self.upper


def issue(kind: str, detail: str) -> str:
    """Keep the reason while bounding diagnostic text per replication."""
    line = detail.split("\n", 1)[0][:160].strip()
    return f"{kind}: {line}" if line else kind


@dataclass(frozen=True, slots=True)
class CoverageTally:
    """Both denominators are retained even when no interval was available."""

    attempted: int
    estimates: int
    available: int
    hits: int
    failure_reasons: dict[str, int]

    @property
    def all_attempt_coverage(self) -> float | None:
        """Give failed and unavailable attempts no coverage credit."""
        return self.hits / self.attempted if self.attempted else None

    @property
    def conditional_coverage(self) -> float | None:
        """Condition on an available and structurally usable interval."""
        return self.hits / self.available if self.available else None

    def as_metrics(self) -> dict[str, Any]:
        """Expose the underlying counts beside the two coverage rates."""
        return {
            "attempted": self.attempted,
            "estimates": self.estimates,
            "estimation_failures": self.attempted - self.estimates,
            "available": self.available,
            "estimates_without_usable_interval": self.estimates - self.available,
            "hits": self.hits,
            "failure_reasons": self.failure_reasons,
            "ci_coverage_all_attempts": self.all_attempt_coverage,
            "ci_coverage_conditional": self.conditional_coverage,
        }


def tally(attempts: Sequence[IntervalAttempt]) -> CoverageTally:
    """Summarize the complete supplied attempt sequence."""
    return CoverageTally(
        attempted=len(attempts),
        estimates=sum(attempt.estimate_available for attempt in attempts),
        available=sum(attempt.width is not None for attempt in attempts),
        hits=sum(attempt.covers for attempt in attempts),
        failure_reasons=dict(Counter(a.failure for a in attempts if a.failure is not None)),
    )


SUITE_EVIDENCE_GAPS = {
    "estimation_lbidd": (
        "lbidd_official_corpus_and_selection_unverified",
        "lbidd_independent_comparator_execution_unverified",
    ),
    "estimation_realcause": (
        "realcause_corpus_and_group_selection_unverified",
        "realcause_independent_comparator_execution_unverified",
    ),
    "hte_interpretable": ("hte_independent_truth_and_comparator_replay_unavailable",),
}


def sibling_publication_limitations(suite_id: str, payload: dict[str, Any]) -> list[str]:
    """Report boundaries beyond a suite's observed replication scores."""
    limits = list(SUITE_EVIDENCE_GAPS[suite_id])
    if (
        payload.get("overall_status") != "passed"
        or not payload.get("n_total")
        or payload.get("n_total") != payload.get("n_passed")
        or payload.get("n_over_budget") != 0
    ):
        limits.append("benchmark_execution_incomplete_or_failed")
    if (
        payload.get("mode") != "acceptance"
        or payload.get("benchmark_tier") != "research_acceptance"
    ):
        limits.append("benchmark_research_acceptance_required")
    return limits


class CaseIntervalPlan(BaseModel):
    """Registered methods and ordered replication identities for one case."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    kind: Literal["estimation", "hte_scoring", "hte_pipeline"]
    methods: tuple[str, ...]
    replications: tuple[str, ...]

    @model_validator(mode="after")
    def unique_names(self) -> Self:
        """Reject ambiguous coordinates in the selected design."""
        for names in (self.methods, self.replications):
            if len(set(names)) != len(names) or any(not name for name in names):
                raise ValueError("planned identities must be unique and nonempty")
        return self


class BoundIntervalAttempt(IntervalAttempt):
    """An interval outcome with the coordinates supplied by its producer."""

    case_id: str
    method_id: str
    replication_id: str
    input_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    point: FiniteFloat | None = None


def input_fingerprint(data: HTEObservationalData, cate: np.ndarray, truth: float) -> str:
    """Bind the actual supplied observations and scoring truth before fitting."""
    import numpy as np

    digest = sha256()
    encoder = json.JSONEncoder(sort_keys=True, separators=(",", ":"), allow_nan=False)
    descriptors = {
        "contract": data.contract_id,
        "features": data.feature_names,
        "confounders": data.confounder_names,
        "metadata": data.metadata,
        "truth": truth,
    }
    for chunk in encoder.iterencode(descriptors):
        digest.update(chunk.encode())

    for role, values in (
        ("covariates", data.covariates),
        ("treatment", data.treatment),
        ("outcome", data.outcome),
        ("confounders", data.confounders),
        ("truth", cate),
    ):
        if values is None:
            digest.update(encoder.encode([role, None]).encode())
            continue
        array = np.ascontiguousarray(values, dtype="<f8")
        digest.update(encoder.encode([role, array.shape]).encode())
        digest.update(memoryview(array).cast("B"))
    if data.sample_ids is not None:
        digest.update(encoder.encode(["sample_ids", data.sample_ids.shape]).encode())
        for sample in data.sample_ids:
            digest.update(
                encoder.encode(
                    [sample.item() if isinstance(sample, np.generic) else sample]
                ).encode()
            )
    return digest.hexdigest()


def bind_interval_attempt(
    outcome: IntervalAttempt,
    *,
    case_id: str,
    method_id: str,
    replication_id: str,
    input_sha256: str | None = None,
    point: float | None = None,
    truth: float | None = None,
) -> BoundIntervalAttempt:
    """Record the original outcome against its actual execution coordinates."""
    return BoundIntervalAttempt(
        **{**outcome.model_dump(), "truth": truth if truth is not None else outcome.truth},
        case_id=case_id,
        method_id=method_id,
        replication_id=replication_id,
        input_sha256=input_sha256,
        point=point if point is not None and math.isfinite(point) else None,
    )


@dataclass(frozen=True, slots=True)
class IntervalReplication:
    """The selected replication with its observed input and scoring truth."""

    case_id: str
    replication_id: str
    input_sha256: str | None = None
    truth: float | None = None

    @classmethod
    def from_input(
        cls,
        case_id: str,
        replication_id: str,
        data: HTEObservationalData,
        cate: np.ndarray,
        truth: float,
    ) -> IntervalReplication:
        """Measure a valid input once for all methods in this replication."""
        import numpy as np

        if (
            not math.isfinite(truth)
            or cate.shape != data.outcome.shape
            or not np.isfinite(cate).all()
        ):
            return cls(case_id, replication_id)
        return cls(case_id, replication_id, input_fingerprint(data, cate, truth), truth)

    def record(
        self, method_id: str, outcome: IntervalAttempt, *, point: float | None = None
    ) -> BoundIntervalAttempt:
        """Bind one method's outcome to the captured replication."""
        return bind_interval_attempt(
            outcome,
            case_id=self.case_id,
            method_id=method_id,
            replication_id=self.replication_id,
            input_sha256=self.input_sha256,
            point=point,
            truth=self.truth,
        )


def seed_attempt_ids(base_seed: int, count: int) -> tuple[str, ...]:
    """Use each actual synthetic input seed as a replication identity."""
    return tuple(f"seed:{seed}" for seed in range(base_seed, base_seed + count))


class _PlanEvidenceError(ValueError):
    """A stored observation fails to reconcile against its frozen selection."""


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise _PlanEvidenceError(reason)


def _case_attempts(
    row: dict[str, Any], plan: CaseIntervalPlan
) -> dict[str, list[BoundIntervalAttempt]]:
    case_id = row["case_id"]
    body = row.get("result_payload")
    if plan.kind == "hte_pipeline":
        _require(isinstance(body, list), "benchmark_interval_results_missing")
        method_rows = {record["method"]: record for record in body}
        _require(len(method_rows) == len(body), "benchmark_interval_method_set_mismatch")
        methods = {method: [record] for method, record in method_rows.items()}
    else:
        _require(isinstance(body, dict), "benchmark_interval_results_missing")
        methods = body
    _require(set(methods) == set(plan.methods), "benchmark_interval_method_set_mismatch")

    available: dict[str, list[BoundIntervalAttempt]] = {}
    input_basis = None
    for method, result in methods.items():
        if plan.kind == "estimation":
            raw = result["attempts"]
        else:
            raw = [record["interval_attempt"] for record in result]
        records = [BoundIntervalAttempt.model_validate(record) for record in raw]
        identities = tuple(
            (record.case_id, record.method_id, record.replication_id) for record in records
        )
        expected = tuple((case_id, method, replication) for replication in plan.replications)
        _require(identities == expected, "benchmark_interval_replication_identity_mismatch")
        basis = [(record.input_sha256, record.truth) for record in records]
        _require(
            input_basis is None or input_basis == basis,
            "benchmark_interval_input_basis_mismatch",
        )
        input_basis = basis
        _require(
            all(
                (record.input_sha256 is not None and record.truth is not None)
                or (
                    record.failure is not None
                    and record.failure.startswith(("input_error", "invalid_ground_truth"))
                )
                for record in records
            ),
            "benchmark_interval_input_basis_missing",
        )
        _require(
            all(not record.estimate_available or record.point is not None for record in records),
            "benchmark_interval_point_estimate_missing",
        )
        if plan.kind == "estimation":
            _require(result["method_name"] == method, "benchmark_interval_method_set_mismatch")
            _check_estimation_aliases(result, records)
        elif plan.kind == "hte_scoring":
            _require(
                all(row["method_name"] == method for row in result),
                "benchmark_interval_method_set_mismatch",
            )
        available[method] = records
    return available


def _check_estimation_aliases(result: dict[str, Any], records: list[BoundIntervalAttempt]) -> None:
    _require(
        result["n_reps"] == len(result["ate_biases"]) == len(records),
        "benchmark_interval_replication_denominator_mismatch",
    )
    widths = [record.width for record in records]
    reported_widths = result["ci_widths"]
    biases = [
        record.point - record.truth
        if record.estimate_available and record.point is not None and record.truth is not None
        else None
        for record in records
    ]
    _require(
        len(reported_widths) == len(widths)
        and all(
            _optional_number_equal(actual, expected)
            for actual, expected in zip(reported_widths, widths, strict=True)
        )
        and all(
            _optional_number_equal(actual, expected)
            for actual, expected in zip(result["ate_biases"], biases, strict=True)
        )
        and result["ci_covers"] == [record.covers for record in records]
        and result["n_failed"] == sum(not record.estimate_available for record in records),
        "benchmark_interval_accounting_mismatch",
    )


def _optional_number_equal(actual: object, expected: float | None) -> bool:
    return actual == expected or (
        expected is None and isinstance(actual, float) and math.isnan(actual)
    )


def interval_observation_digest(payload: dict[str, Any]) -> str:
    """Bind the producer plan and observation rows separately from derived scores."""
    # Bind the plan and producer's observed row content. Derived report metrics can be rebuilt.
    fields = ("case_id", "name", "status", "verdict", "runtime_budget_exceeded", "result_payload")
    observed = {
        "suite_id": payload["suite_id"],
        "run_id": payload.get("run_id"),
        "plan": payload["interval_plan"],
        "cases": [{name: row.get(name) for name in fields} for row in payload["cases"]],
    }
    digest = sha256()
    encoder = json.JSONEncoder(sort_keys=True, separators=(",", ":"))
    for chunk in encoder.iterencode(observed):
        digest.update(chunk.encode())
    return digest.hexdigest()


def _validated_attempts(payload: dict[str, Any]) -> dict[str, list[BoundIntervalAttempt]]:
    _require("interval_plan" in payload, "benchmark_interval_plan_missing")
    _require(
        payload.get("interval_evidence_version") == 1, "benchmark_interval_version_unavailable"
    )
    plans = TypeAdapter(dict[str, CaseIntervalPlan]).validate_json(
        json.dumps(payload["interval_plan"])
    )
    rows = payload["cases"]
    _require(isinstance(rows, list) and bool(rows), "benchmark_interval_case_set_mismatch")
    identified = {case["case_id"]: case for case in rows}
    _require(
        len(rows) == len(identified) == payload.get("n_total")
        and set(identified) == set(plans)
        and all(case_id and case_id == row["name"] for case_id, row in identified.items()),
        "benchmark_interval_case_set_mismatch",
    )
    by_method: dict[str, list[BoundIntervalAttempt]] = {}
    for case_id, row in identified.items():
        plan = plans[case_id]
        allowed_kinds = (
            ("hte_scoring", "hte_pipeline")
            if payload["suite_id"] == "hte_interpretable"
            else ("estimation",)
        )
        _require(plan.kind in allowed_kinds, "benchmark_interval_result_kind_mismatch")
        _require(
            bool(plan.methods and plan.replications),
            "benchmark_interval_plan_empty",
        )
        for method, attempts in _case_attempts(row, plan).items():
            by_method.setdefault(method, []).extend(attempts)
    _require(
        payload.get("interval_observation_sha256") == interval_observation_digest(payload),
        "benchmark_interval_observations_changed",
    )
    return by_method


def summarize_report_intervals(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Recompute diagnostics only for the complete producer-bound plan."""
    return {
        method: tally(attempts).as_metrics()
        for method, attempts in _validated_attempts(payload).items()
    }


def _observed_calibration(
    payload: dict[str, Any],
    attempts: dict[str, list[BoundIntervalAttempt]],
    coverage: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    from benchmarks.research_metrics import summarize_calibration_metrics

    metadata: dict[str, list[dict[str, Any]]] = {}
    for case in payload["cases"]:
        results = case["result_payload"]
        if not isinstance(results, dict):
            continue  # The HTE pipeline records bounds but no CATE calibration diagnostics.
        for method, result in results.items():
            source = result if isinstance(result, list) else result.get("calibration_records", ())
            metadata.setdefault(method, []).extend(
                {"eceth": entry.get("eceth"), "calibration_mode": entry.get("calibration_mode")}
                for entry in source
                if isinstance(entry, dict) and not entry.get("failed")
            )

    projection = {}
    for method, records in attempts.items():
        widths = [width for attempt in records if (width := attempt.width) is not None]
        scale = max(widths, default=0.0)
        width_mean = (
            scale * (math.fsum(width / scale for width in widths) / len(widths)) if scale else 0.0
        )
        diagnostics = summarize_calibration_metrics(metadata.get(method, []))
        eceth = diagnostics.get("eceth_mean")
        projection[method] = {
            "ci_coverage_mean": coverage[method]["ci_coverage_conditional"],
            "ci_width_mean": width_mean if widths else None,
            "eceth_mean": eceth if eceth is not None and math.isfinite(eceth) else None,
            "calibration_mode_counts": diagnostics.get("calibration_mode_counts", {}),
            "n_records": len(widths),
        }
    return projection


def withhold_interval_metrics(payload: dict[str, Any]) -> None:
    """Clear quality display fields when the observed set cannot be established."""
    for name in (
        "aggregate_metrics",
        "standardized_metrics",
        "ranking_summary",
        "dataset_group_summaries",
        "flagship_presence",
        "selection_manifest",
        "overlap_diagnostics",
        "calibration_metrics",
        "prioritization_metrics",
    ):
        payload[name] = {}
    cases = payload.get("cases")
    if isinstance(cases, list) and any(isinstance(row, dict) and "metrics" in row for row in cases):
        payload["cases"] = [
            {key: value for key, value in row.items() if key != "metrics"}
            if isinstance(row, dict)
            else row
            for row in cases
        ]
    payload.update(pass_rate=None, public_claim_eligible=False)


def seal_sibling_report(
    payload: dict[str, Any], interval_plan: dict[str, CaseIntervalPlan]
) -> dict[str, Any]:
    """Attach the producer's pre-run plan and bind the observed report rows."""
    payload["interval_evidence_version"] = 1
    payload["interval_plan"] = {
        name: plan.model_dump(mode="json") for name, plan in interval_plan.items()
    }
    payload["interval_observation_sha256"] = interval_observation_digest(payload)
    return finalize_sibling_report(payload)


def finalize_sibling_report(payload: dict[str, Any]) -> dict[str, Any]:
    """Read case evidence against its original binding and withhold incomplete rates."""
    limits = sibling_publication_limitations(payload["suite_id"], payload)
    try:
        attempts = _validated_attempts(payload)
        coverage = {method: tally(records).as_metrics() for method, records in attempts.items()}
        calibration = _observed_calibration(payload, attempts, coverage)
    except _PlanEvidenceError as exc:
        failure = str(exc)
    except (KeyError, TypeError, ValueError, AttributeError):
        failure = "benchmark_interval_attempt_record_invalid"
    else:
        payload["aggregate_metrics"] = {
            **(payload.get("aggregate_metrics") or {}),
            "interval_coverage": coverage,
        }
        payload.update(
            interval_evidence_status="complete",
            calibration_metrics=calibration,
            publication_limitations=limits,
            public_claim_eligible=not limits,
        )
        return payload
    # Historical and damaged reports retain their raw rows, but cannot yield an improved score.
    withhold_interval_metrics(payload)
    payload.update(
        interval_evidence_status="unestablished",
        publication_limitations=[*limits, failure],
    )
    return payload
