"""Formalizer agents: draft -> canonical Trinity artifacts."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from graphlib import CycleError, TopologicalSorter
from typing import Any, Literal, NoReturn

from pydantic import ValidationError

from polisyos.common.logger import get_logger
from polisyos.common.serialization import extract_llm_json_object
from polisyos.core.canon import CanonSpec, to_canonical_bytes, truncated_hash
from polisyos.core.llm import LLMManagedProducerOutcomeError, has_managed_prepared_producer_request
from polisyos.ir.governance import ORDERED_POLICY_SPEC_SCHEMA_VERSION, schedule_range
from polisyos.ir.governance.policy_spec import InterventionSpec as TrinityInterventionSpec
from polisyos.ir.governance.policy_spec import ParameterSpec, PolicySpec
from polisyos.ir.governance.problem_frame import PolicyDomainIdentity, ProblemDomain
from polisyos.ir.governance.problem_frame import (
    ProblemFrame as TrinityProblemFrame,
)
from polisyos.ir.kernel import DEFAULT_MECHANISM_REGISTRY
from polisyos.ir.kernel.metrics import (
    ProductionMetricTaxonomy,
    build_production_metric_taxonomy,
    canonicalize_metric_id_with_diagnostics,
    taxonomy_diagnostic_note,
)
from polisyos.ir.model_layer.model_spec import (
    AgentConfig,
    AssumptionSpec,
    AssumptionType,
    EnvironmentConfig,
    ModelSpec,
)
from polisyos.ir.trinity import TRINITY_BUNDLE_SCHEMA_VERSION, TrinityBundle
from polisyos.scientist.agent._llm_timeouts import resolve_agent_llm_timeout_s
from polisyos.scientist.agent.prompts import get_formalizer_prompt
from polisyos.scientist.agent.protocols import DraftResult, FormalizerAgent
from polisyos.scientist.orchestration.engine.error_semantics import emit_degraded_path
from polisyos.scientist.orchestration.llm import TracedLLMClient
from polisyos.scientist.orchestration.llm._n4_request import _request_args

ZERO_ARTIFACT_REF = f"sha256:{'0' * 64}"
FINAL_POLICY_CLAIMS_SCHEMA_VERSION = "policyos.scientist.final_policy_claims.v1"
_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_ARTIFACT_ID_RE = re.compile(r"^sha256:[a-f0-9]{64}$")
logger = get_logger(__name__)
_SCHEMA_HEALING_MODE_ENV = "POLISYOS_FORMALIZER_SCHEMA_HEALING_MODE"
FINAL_POLICY_CLAIM_FAMILIES = frozenset(
    {
        "recommendation",
        "empirical",
        "numerical",
        "causal",
        "normative",
        "forecast",
        "distributional",
        "implementation",
        "caveat",
    }
)
_CLAIM_FAMILY_ALIASES = {
    "advice": "recommendation",
    "claim": "empirical",
    "compliance": "normative",
    "distribution": "distributional",
    "equity": "distributional",
    "evidence": "empirical",
    "factual": "empirical",
    "impact": "causal",
    "legal": "normative",
    "number": "numerical",
    "numeric": "numerical",
    "operational": "implementation",
    "policy_recommendation": "recommendation",
    "quantitative": "numerical",
    "risk": "caveat",
    "scenario": "forecast",
}


def _resolve_formalizer_retries() -> int:
    raw = os.getenv("POLISYOS_FORMALIZER_LLM_RETRIES", "2")
    try:
        return max(0, int(raw.strip()))
    except ValueError:
        return 2


class FormalizerSchemaValidationError(ValueError):
    """Structured formalizer schema failure for strict production/debug gates."""

    def __init__(
        self,
        message: str,
        *,
        phase: str,
        field_errors: list[dict[str, Any]],
        draft_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.field_errors = [dict(item) for item in field_errors]
        self.failure = {
            "code": "llm_formalizer_schema_validation_failed",
            "layer": "llm_formalizer",
            "phase": phase,
            "message": message,
            "retryable": False,
            "next_action": (
                "Fix the formalizer prompt/output schema or disable strict schema mode "
                "only for exploratory local runs."
            ),
            "artifact_refs": {},
            "variant_failures": [],
            "field_errors": self.field_errors,
        }
        if draft_id:
            self.failure["draft_id"] = draft_id


def _resolve_schema_healing_mode(raw_mode: str | None) -> str:
    raw = raw_mode if raw_mode is not None else os.getenv(_SCHEMA_HEALING_MODE_ENV)
    mode = str(raw or "audit").strip().lower().replace("-", "_")
    if mode in {"strict", "fail", "failure", "error"}:
        return "strict"
    return "audit"


# Only spellings for the same base and operation are interchangeable.
_RATE_KEYS = {
    "income_tax": ("rate", "tax_rate"),
    "tax_subsidy": ("rate", "subsidy_rate"),
}

_AGENT_UTILITIES = frozenset({"crra", "cara", "epstein_zin"})
_DRAFT_FIELDS = frozenset(TrinityInterventionSpec.model_fields) | {
    "name",
    "mechanism_type",
    "parameters",
    "description",
    "summary",
    "rationale",
    "grounding",
    "norm_refs",
    "claim_refs",
    "evidence_refs",
    "data_refs",
    "unsupported_composition",
}
# Reject relation-shaped top-level draft terms. Nested `params` remain operator-owned.
_UNSUPPORTED_DRAFT_COMPOSITION_FIELDS = frozenset(
    {
        "after",
        "all_of",
        "alternatives",
        "alternative_group",
        "any_of",
        "before",
        "conditional",
        "condition",
        "depends_on",
        "else",
        "exclusive_with",
        "guard",
        "if",
        "must_together",
        "must_together_with",
        "mutually_exclusive_with",
        "not",
        "one_of",
        "on_missing",
        "precedes",
        "requires",
        "then",
        "unless",
        "when",
    }
)


_MODEL_INTERACTION_TOPOLOGY_ALIASES = {
    "complete": "random",
    "fully_mixed": "random",
    "mixed": "random",
    "well_mixed": "random",
    "grid": "lattice",
    "graph": "network",
    "networked": "network",
    "geo": "spatial",
    "geospatial": "spatial",
}
_MODEL_FIDELITY_LEVEL_ALIASES = {
    "fast": "surrogate_fluid",
    "low": "surrogate_fluid",
    "fluid": "surrogate_fluid",
    "discrete": "surrogate_discrete",
    "medium": "hybrid",
    "mid": "hybrid",
    "high": "full_discrete",
    "full": "full_discrete",
}
_PROBLEM_DOMAIN_ALIASES = {
    "health": "healthcare",
    "health_care": "healthcare",
    "medical": "healthcare",
    "public_health": "healthcare",
    "industrial": "custom",
    "industrial_policy": "custom",
    "industrial_resilience": "custom",
}
_OBJECTIVE_DIRECTION_ALIASES = {
    "maintain_above": "maintain_range",
    "maintain_above_threshold": "maintain_range",
    "maintain_below": "maintain_range",
    "maintain_below_threshold": "maintain_range",
    "maintain_threshold": "maintain_range",
    "keep_above_threshold": "maintain_range",
    "keep_below_threshold": "maintain_range",
}
_POLICY_PARAMETER_FIELD_ALIASES = {
    "intervention__id": "intervention_id",
}


def _normalize_id(raw: str, *, prefix: str) -> str:
    value = re.sub(r"[^a-z0-9_]+", "_", raw.lower()).strip("_")
    value = re.sub(r"_+", "_", value)
    if not value:
        value = prefix
    if not value[0].isalpha():
        value = f"{prefix}_{value}"
    if _ID_RE.fullmatch(value):
        return value
    digest = truncated_hash(raw, length=10)
    return f"{prefix}_{digest}"


def _clean_text(value: Any, *, max_length: int = 4000) -> str:
    text = str(value or "").strip()
    text = re.sub(r"\s+", " ", text)
    return text[:max_length]


def _first_text(payload: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = payload.get(key)
        if value is not None:
            text = _clean_text(value)
            if text:
                return text
    return ""


def _as_claim_refs(value: Any) -> list[str]:
    if isinstance(value, str):
        text = _clean_text(value, max_length=256)
        return [text] if text else []
    if not isinstance(value, list | tuple | set):
        return []
    refs: list[str] = []
    for item in value:
        text = _clean_text(item, max_length=256)
        if text and text not in refs:
            refs.append(text)
    return refs


def _claim_refs(payload: dict[str, Any], keys: tuple[str, ...]) -> list[str]:
    refs: list[str] = []
    grounding = payload.get("grounding")
    for key in keys:
        refs.extend(_as_claim_refs(payload.get(key)))
        if isinstance(grounding, dict):
            refs.extend(_as_claim_refs(grounding.get(key)))
    deduped: list[str] = []
    for ref in refs:
        if ref not in deduped:
            deduped.append(ref)
    return deduped


def _parse_major_claim_status(value: Any, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in {"false", "0", "no", "minor", "non_major", "supporting"}:
            return False
        if normalized in {"true", "1", "yes", "major", "primary", "blocking"}:
            return True
    return bool(value)


def _classify_claim_family(text: str, payload: dict[str, Any] | None = None) -> str:
    payload = payload or {}
    lowered = text.casefold()
    if any(key in payload for key in ("metric", "value", "numeric_value", "claim_value")):
        return "numerical"
    if re.search(r"(^|\s)[+-]?\d+(\.\d+)?\s*(%|percent|percentage points?|pp\b)", lowered):
        return "numerical"
    if any(
        token in lowered
        for token in (
            "authorized",
            "complies",
            "eligible",
            "legal",
            "norm",
            "required by",
            "statutory",
        )
    ):
        return "normative"
    if any(
        token in lowered
        for token in (
            "causes",
            "causal",
            "because of",
            "effect of",
            "impact of",
            "leads to",
            "treatment effect",
        )
    ):
        return "causal"
    if any(
        token in lowered
        for token in (
            "forecast",
            "expected to",
            "projected",
            "scenario",
            "will likely",
        )
    ):
        return "forecast"
    if any(
        token in lowered
        for token in (
            "distributional",
            "equity",
            "low-income",
            "regional",
            "subgroup",
            "vulnerable",
        )
    ):
        return "distributional"
    if any(
        token in lowered
        for token in (
            "dashboard",
            "implementation",
            "monitoring",
            "publish",
            "rollout",
        )
    ):
        return "implementation"
    if any(
        token in lowered
        for token in (
            "caveat",
            "limited",
            "residual risk",
            "uncertain",
            "uncertainty",
        )
    ):
        return "caveat"
    if any(
        token in lowered
        for token in (
            "observed",
            "evidence",
            "data show",
            "measured",
        )
    ):
        return "empirical"
    return "recommendation"


def _normalize_claim_family(
    raw_family: Any,
    *,
    text: str,
    payload: dict[str, Any],
) -> tuple[str, dict[str, Any] | None]:
    raw_text = _clean_text(raw_family, max_length=128)
    if not raw_text:
        return _classify_claim_family(text, payload), None
    normalized = _normalize_id(raw_text, prefix="claim_family")
    family = _CLAIM_FAMILY_ALIASES.get(normalized, normalized)
    if family in FINAL_POLICY_CLAIM_FAMILIES:
        return family, None
    inferred = _classify_claim_family(text, payload)
    return inferred, {
        "code": "unsupported_claim_family_normalized",
        "severity": "warn",
        "raw_claim_family": raw_text,
        "normalized_claim_family": inferred,
        "message": (f"Unsupported claim family {raw_text!r} was normalized to {inferred!r}."),
    }


def _claim_grounding(payload: dict[str, Any]) -> dict[str, Any]:
    grounding = payload.get("grounding")
    if not isinstance(grounding, dict):
        grounding = {}
    rationale = _first_text(
        {**grounding, **payload},
        (
            "no_grounding_rationale",
            "grounding_rationale",
            "not_grounded_rationale",
        ),
    )
    return {
        "data_refs": _claim_refs(
            payload,
            (
                "data_refs",
                "data_source_refs",
                "source_refs",
                "fabric_refs",
                "data_snapshot_refs",
            ),
        ),
        "method_refs": _claim_refs(
            payload,
            ("method_refs", "foundry_method_refs", "analysis_refs"),
        ),
        "norm_refs": _claim_refs(
            payload,
            ("norm_refs", "normative_refs", "norm_ids", "legal_refs"),
        ),
        "no_grounding_rationale": rationale or None,
    }


def _copy_claim_field(
    claim: dict[str, Any],
    payload: dict[str, Any],
    *,
    source_key: str,
    target_key: str | None = None,
) -> None:
    if source_key in payload and payload[source_key] is not None:
        claim[target_key or source_key] = payload[source_key]


def _normalize_final_policy_claim(
    payload: dict[str, Any],
    *,
    index: int,
    source: str,
    default_major: bool,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    issues: list[dict[str, Any]] = []
    text = _first_text(
        payload,
        ("text", "claim", "statement", "summary", "description", "rationale"),
    )
    if not text:
        return None, [
            {
                "code": "policy_claim_text_missing",
                "severity": "warn",
                "source": source,
                "message": "A candidate policy claim was skipped because it had no text.",
            }
        ]

    family, family_issue = _normalize_claim_family(
        payload.get("claim_family")
        or payload.get("family")
        or payload.get("claim_type")
        or payload.get("type"),
        text=text,
        payload=payload,
    )
    if family_issue is not None:
        issues.append({**family_issue, "source": source})

    raw_claim_id = _clean_text(
        payload.get("claim_id")
        or payload.get("id")
        or f"{source}_{index + 1}_{truncated_hash(text, length=8)}",
        max_length=128,
    )
    claim_id = _normalize_id(raw_claim_id, prefix="claim")
    major = _parse_major_claim_status(
        payload.get("major")
        if "major" in payload
        else payload.get("importance") or payload.get("status"),
        default=default_major,
    )
    grounding = _claim_grounding(payload)
    claim: dict[str, Any] = {
        "claim_id": claim_id,
        "claim_family": family,
        "claim_type": family,
        "major": major,
        "text": text,
        "source": source,
        "grounding": grounding,
    }
    for key in ("data_refs", "method_refs", "norm_refs"):
        if grounding[key]:
            claim[key] = list(grounding[key])
    if grounding["no_grounding_rationale"]:
        claim["no_grounding_rationale"] = grounding["no_grounding_rationale"]

    for key in (
        "policy_action",
        "action",
        "intervention",
        "intervention_id",
        "metric",
        "value",
        "numeric_value",
        "claim_value",
        "tolerance",
        "unit",
        "direction",
        "confidence",
        "extraction_confidence",
    ):
        _copy_claim_field(claim, payload, source_key=key)
    return claim, issues


def _model_dump_or_dict(value: Any) -> dict[str, Any]:
    if hasattr(value, "model_dump"):
        return dict(value.model_dump(mode="json"))
    if isinstance(value, dict):
        return dict(value)
    return dict(vars(value))


def _intervention_claim_payloads(
    draft: DraftResult,
    trinity_bundle: TrinityBundle | None,
) -> list[dict[str, Any]]:
    raw_items: list[Any] = []
    if draft.interventions:
        raw_items.extend(draft.interventions)
    elif trinity_bundle is not None:
        raw_items.extend(list(getattr(trinity_bundle.policy_spec, "interventions", []) or []))

    payloads: list[dict[str, Any]] = []
    for index, raw_item in enumerate(raw_items):
        try:
            item = _model_dump_or_dict(raw_item)
        except (TypeError, ValueError):
            continue
        intervention_id = _clean_text(
            item.get("intervention_id") or item.get("name") or f"intervention_{index + 1}",
            max_length=128,
        )
        kind = _clean_text(item.get("kind") or item.get("mechanism_type") or "policy_action")
        description = _first_text(item, ("description", "summary", "rationale"))
        action_text = description or f"Implement {kind.replace('_', ' ')} for {intervention_id}."
        payloads.append(
            {
                "claim_id": f"rec_{intervention_id}",
                "claim_family": "recommendation",
                "major": True,
                "text": action_text,
                "policy_action": description or kind,
                # A fallback label can identify a display row, never an action.
                **(
                    {"intervention_id": item["intervention_id"].strip()}
                    if isinstance(item.get("intervention_id"), str)
                    and item["intervention_id"].strip()
                    else {}
                ),
                "grounding": _claim_grounding(item),
            }
        )
    return payloads


def _narrative_fallback_claim_payload(draft: DraftResult) -> dict[str, Any] | None:
    text = _clean_text(draft.narrative)
    if not text:
        return None
    sentence = re.split(r"(?<=[.!?])\s+", text, maxsplit=1)[0]
    return {
        "claim_id": f"rec_{draft.draft_id}",
        "claim_family": "recommendation",
        "major": True,
        "text": sentence,
        "no_grounding_rationale": (
            "Generated from draft narrative because no explicit claim supports or "
            "intervention claims were available; human review required."
        ),
    }


def _dedupe_claims(claims: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    seen: set[bytes] = set()
    spec = CanonSpec(forbid_floats=False, exclude_none=False)
    for claim in claims:
        # Separate actions and grounds can have identical display copy.
        signature = to_canonical_bytes(claim, spec)
        if signature in seen:
            continue
        seen.add(signature)
        deduped.append(claim)
    return deduped


def build_final_policy_claims_report(
    *,
    draft: DraftResult,
    trinity_bundle: TrinityBundle | None = None,
) -> dict[str, Any]:
    """Extract a machine-readable final-claims sidecar from a policy draft."""
    issues: list[dict[str, Any]] = []
    claims: list[dict[str, Any]] = []

    raw_supports = draft.claim_supports if isinstance(draft.claim_supports, list) else []
    for index, raw_support in enumerate(raw_supports):
        if not isinstance(raw_support, dict):
            issues.append(
                {
                    "code": "policy_claim_support_unreadable",
                    "severity": "warn",
                    "message": "A non-object claim support entry was skipped.",
                    "source": "draft_claim_support",
                }
            )
            continue
        claim, claim_issues = _normalize_final_policy_claim(
            raw_support,
            index=index,
            source="draft_claim_support",
            default_major=True,
        )
        issues.extend(claim_issues)
        if claim is not None:
            claims.append(claim)

    if not any(bool(claim.get("major")) for claim in claims):
        for index, payload in enumerate(_intervention_claim_payloads(draft, trinity_bundle)):
            claim, claim_issues = _normalize_final_policy_claim(
                payload,
                index=index,
                source="trinity_policy_spec",
                default_major=True,
            )
            issues.extend(claim_issues)
            if claim is not None:
                claims.append(claim)

    human_review_required = False
    if not claims:
        fallback_payload = _narrative_fallback_claim_payload(draft)
        if fallback_payload is not None:
            human_review_required = True
            claim, claim_issues = _normalize_final_policy_claim(
                fallback_payload,
                index=0,
                source="draft_narrative_fallback",
                default_major=True,
            )
            issues.extend(claim_issues)
            if claim is not None:
                claims.append(claim)
            issues.append(
                {
                    "code": "policy_claim_extraction_ambiguous",
                    "severity": "warn",
                    "message": (
                        "Final policy claims were inferred from narrative text and "
                        "require human review."
                    ),
                    "source": "draft_narrative_fallback",
                }
            )

    claims = _dedupe_claims(claims)
    major_claims = [claim for claim in claims if bool(claim.get("major"))]
    if not claims:
        issues.append(
            {
                "code": "policy_claim_extraction_failed",
                "severity": "fail",
                "message": "No machine-readable final policy claims could be extracted.",
                "source": "formalizer",
            }
        )
    elif not major_claims:
        issues.append(
            {
                "code": "no_major_policy_claims",
                "severity": "fail",
                "message": "Final policy artifact has no machine-readable major claims.",
                "source": "formalizer",
            }
        )

    if any(issue.get("severity") == "fail" for issue in issues):
        extraction_status = "fail"
    elif human_review_required or any(
        issue.get("code") == "policy_claim_extraction_ambiguous" for issue in issues
    ):
        extraction_status = "review_required"
        human_review_required = True
    else:
        extraction_status = "pass"

    families: dict[str, int] = {}
    for claim in claims:
        family = str(claim.get("claim_family") or "unknown")
        families[family] = families.get(family, 0) + 1

    return {
        "schema_version": FINAL_POLICY_CLAIMS_SCHEMA_VERSION,
        "extraction_status": extraction_status,
        "human_review_required": human_review_required,
        "draft_id": draft.draft_id,
        "problem_frame_ref": draft.problem_frame_ref,
        "created_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "human_artifact": {
            "kind": "scientist.policy_draft",
            "draft_id": draft.draft_id,
            "narrative": draft.narrative,
            "rationale": draft.rationale,
        },
        "claims": claims,
        "major_claims": major_claims,
        "issues": issues,
        "summary": {
            "claim_count": len(claims),
            "major_claim_count": len(major_claims),
            "claim_families": families,
        },
    }


def _unique_id(base: str, used: set[str], *, prefix: str, discriminator: str) -> str:
    """Return a Trinity-safe identifier that is unique within the current artifact."""
    candidate = base
    suffix = 1
    while candidate in used:
        suffix += 1
        digest = truncated_hash(f"{discriminator}:{suffix}", length=6)
        candidate = _normalize_id(f"{base}_{suffix}_{digest}", prefix=prefix)
    used.add(candidate)
    return candidate


def _infer_domain(text: str) -> ProblemDomain:
    """Leave domain unspecified when the draft carries only a frame reference."""
    del text
    return ProblemDomain.CUSTOM


def _default_target() -> dict[str, Any]:
    return {
        "kind": "predicate",
        "field": "id",
        "operator": "==",
        "value": "all",
    }


def _default_schedule() -> dict[str, Any]:
    return {"start_step": 0, "duration_steps": 12}


def _canonicalize_param_value(value: Any) -> Any:
    """Convert generated fallback params to Trinity-safe canonical values."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return str(value)
        return format(Decimal(str(value)), "f")
    if isinstance(value, dict):
        return {str(key): _canonicalize_param_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonicalize_param_value(item) for item in value]
    return value


def _canonicalize_params(params: dict[str, Any]) -> dict[str, Any]:
    return {str(key): _canonicalize_param_value(value) for key, value in params.items()}


def _plain_decimal(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _coerce_rate(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        multiplier = Decimal("1")
        if text.endswith("%"):
            text = text[:-1].strip()
            multiplier = Decimal("0.01")
        try:
            rate = Decimal(text) * multiplier
        except InvalidOperation:
            return None
    elif isinstance(value, Decimal):
        rate = value
    elif isinstance(value, int):
        rate = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            return None
        rate = Decimal(str(value))
    else:
        return None

    if not rate.is_finite() or rate < Decimal("0") or rate > Decimal("1"):
        return None
    return _plain_decimal(rate)


def _normalize_adaptive_params(params: dict[str, Any]) -> None:
    """Keep the proposed slots and decline to substitute social goals for agent utility."""
    if "weights_artifact" in params and not _is_valid_artifact_ref(params["weights_artifact"]):
        raise FormalizerSchemaValidationError(
            "Unresolved agent weights cannot be replaced by a default model.",
            phase="intervention_parameters",
            field_errors=[{"path": "params.weights_artifact", "error": "invalid_artifact_ref"}],
        )
    if "utility" in params:
        utility = params["utility"]
        canonical = _enum_alias_key(utility)
        if canonical not in _AGENT_UTILITIES:
            raise FormalizerSchemaValidationError(
                "Unresolved agent utility. A policy objective cannot select a behavior model.",
                phase="intervention_parameters",
                field_errors=[
                    {"path": "params.utility", "error": "unsupported_agent_utility", "raw": utility}
                ],
            )
        params["utility"] = canonical

    if isinstance(params.get("observation_space"), str):
        params["observation_space"] = [params["observation_space"]]
    action = params.get("action_space")
    if not isinstance(action, dict):
        return
    if isinstance(action.get("affects"), str):
        action["affects"] = [action["affects"]]
    choices = action.get("actions")
    if action.get("type") == "discrete" and isinstance(choices, list) and choices:
        action.setdefault("n_categories", len(choices))


def _enum_alias_key(value: Any) -> str:
    return str(value or "").strip().lower().replace("-", "_").replace(" ", "_")


def _schema_healing_event(path: str, raw: object, normalized: str) -> dict[str, Any]:
    return {
        "path": path,
        "raw": raw,
        "normalized": normalized,
        "note": f"schema_healed:{path}:{raw}->{normalized}",
    }


def _loc_parent(data: object, loc: tuple[object, ...]) -> object:
    current = data
    for item in loc:
        if isinstance(item, int):
            if not isinstance(current, list) or item >= len(current):
                return None
            current = current[item]
            continue
        if not isinstance(current, dict) or item not in current:
            return None
        current = current[item]
    return current


def _strip_verified_unknown_extra_fields(
    data: dict[str, Any],
    exc: ValidationError,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for error in exc.errors():
        if error.get("type") != "extra_forbidden":
            continue
        loc = tuple(error.get("loc") or ())
        if not loc:
            continue
        if loc[:2] == ("policy_spec", "interventions"):
            raise FormalizerSchemaValidationError(
                "Unresolved intervention field cannot be removed.",
                phase="intervention_parameters",
                field_errors=[{"path": ".".join(map(str, loc)), "error": "unresolved_field"}],
            )
        parent = _loc_parent(data, loc[:-1])
        field = loc[-1]
        if not isinstance(parent, dict) or not isinstance(field, str) or field not in parent:
            continue
        raw = parent.pop(field)
        path = ".".join(str(item) for item in loc)
        events.append(
            {
                "path": path,
                "raw": raw,
                "normalized": "stripped_unknown_extra_field",
                "note": f"schema_healed:{path}:unknown_extra_stripped",
            }
        )
    return events


def _unwrap_trinity_root_wrapper(
    data: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    root = data.get("root")
    if not isinstance(root, dict):
        return data, []
    if not {"problem_frame", "policy_spec", "model_spec"}.issubset(root):
        return data, []
    unexpected_outer_keys = set(data).difference({"root", "schema_version"})
    if unexpected_outer_keys:
        raise ValueError(
            "Ambiguous Trinity root wrapper contains sibling payload fields: "
            f"{sorted(unexpected_outer_keys)}"
        )
    outer_schema_version = data.get("schema_version")
    inner_schema_version = root.get("schema_version")
    if outer_schema_version is not None and outer_schema_version != inner_schema_version:
        raise ValueError("Trinity root wrapper schema_version disagrees with its payload.")
    return root, [
        {
            "path": "root",
            "raw": sorted(data),
            "normalized": "unwrapped_trinity_bundle_root",
            "note": "schema_healed:root:trinity_bundle_root_unwrapped",
        }
    ]


def _normalize_model_spec_aliases_for_validation(data: object) -> list[dict[str, Any]]:
    healing_events: list[dict[str, Any]] = []
    if not isinstance(data, dict):
        return healing_events
    model_spec = data.get("model_spec")
    if not isinstance(model_spec, dict):
        return healing_events

    notes = [str(note) for note in model_spec.get("notes") or [] if str(note).strip()]

    def _append_healing(path: str, raw: object, normalized: str) -> None:
        event = _schema_healing_event(path, raw, normalized)
        note = str(event["note"])
        healing_events.append(event)
        if note not in notes and len(notes) < 50:
            notes.append(note)

    agent_config = model_spec.get("agent_config")
    if isinstance(agent_config, dict):
        raw_topology = agent_config.get("interaction_topology")
        topology_key = _enum_alias_key(raw_topology)
        normalized_topology = _MODEL_INTERACTION_TOPOLOGY_ALIASES.get(topology_key)
        if normalized_topology is not None:
            agent_config["interaction_topology"] = normalized_topology
            _append_healing(
                "model_spec.agent_config.interaction_topology",
                raw_topology,
                normalized_topology,
            )

    raw_fidelity = model_spec.get("fidelity_level")
    fidelity_key = _enum_alias_key(raw_fidelity)
    normalized_fidelity = _MODEL_FIDELITY_LEVEL_ALIASES.get(fidelity_key)
    if normalized_fidelity is not None:
        model_spec["fidelity_level"] = normalized_fidelity
        _append_healing("model_spec.fidelity_level", raw_fidelity, normalized_fidelity)

    if "data_snapshot_ref" not in model_spec:
        for alias in ("data_snapshot_artifact", "data_snapshot", "snapshot_ref"):
            raw_ref = model_spec.pop(alias, None)
            if raw_ref is None:
                continue
            model_spec["data_snapshot_ref"] = str(raw_ref)
            _append_healing("model_spec.data_snapshot_ref", raw_ref, str(raw_ref))
            break

    model_spec["notes"] = notes
    return healing_events


def _operator_identity(
    kind: str, params: dict[str, Any], *, index: int, draft_id: str | None = None
) -> tuple[str, dict[str, Any]]:
    """Keep the exact unbound spelling in both draft and model paths."""
    if not _ID_RE.fullmatch(kind):
        # Preserve the original spelling of a lever outside Trinity's identifier
        # grammar. Its placeholder must never collide with a registered action.
        if "candidate_lever_id" in params and params["candidate_lever_id"] != kind:
            raise FormalizerSchemaValidationError(
                "Draft operator disagrees with its candidate reference.",
                phase="draft_interventions",
                field_errors=[{"path": f"interventions[{index}].kind", "error": "conflict"}],
                draft_id=draft_id,
            )
        params = {**params, "candidate_lever_id": kind}
        kind = f"unbound_{truncated_hash(kind, length=16)}"
    return kind, params


def _normalize_policy_spec_aliases_for_validation(data: object) -> list[dict[str, Any]]:
    healing_events: list[dict[str, Any]] = []
    if not isinstance(data, dict):
        return healing_events
    policy_spec = data.get("policy_spec")
    if not isinstance(policy_spec, dict):
        return healing_events
    actions = policy_spec.get("interventions")
    if isinstance(actions, list):
        for index, action in enumerate(actions):
            if not isinstance(action, dict):
                continue
            raw = action.get("kind")
            params = action.get("params", {})
            if not isinstance(raw, str) or not raw.strip() or not isinstance(params, dict):
                continue
            kind, encoded = _operator_identity(raw, params, index=index)
            if kind != raw:
                action.update(kind=kind, params=encoded)
                healing_events.append(
                    _schema_healing_event(f"policy_spec.interventions[{index}].kind", raw, kind)
                )
    parameters = policy_spec.get("parameters")
    if not isinstance(parameters, list):
        return healing_events

    for index, item in enumerate(parameters):
        if not isinstance(item, dict):
            continue
        for alias, canonical in _POLICY_PARAMETER_FIELD_ALIASES.items():
            if alias not in item:
                continue
            raw_value = item[alias]
            if canonical in item and item[canonical] != raw_value:
                raise ValueError(
                    "Conflicting formalizer parameter aliases at "
                    f"policy_spec.parameters[{index}]: {alias} != {canonical}"
                )
            item.pop(alias)
            item[canonical] = raw_value
            healing_events.append(
                _schema_healing_event(
                    f"policy_spec.parameters[{index}].{alias}",
                    alias,
                    canonical,
                )
            )
    return healing_events


def _normalize_problem_frame_metric_aliases_for_validation(
    data: object,
    *,
    taxonomy: ProductionMetricTaxonomy | None = None,
    fail_unknown: bool = False,
) -> list[dict[str, Any]]:
    healing_events: list[dict[str, Any]] = []
    if not isinstance(data, dict):
        return healing_events
    problem_frame = data.get("problem_frame")
    if not isinstance(problem_frame, dict):
        return healing_events
    active_taxonomy = taxonomy or build_production_metric_taxonomy()

    notes = [str(note) for note in problem_frame.get("notes") or [] if str(note).strip()]

    def _append_diagnostics(diagnostics: list[dict[str, Any]]) -> None:
        healing_events.extend(diagnostics)
        for diagnostic in diagnostics:
            note = taxonomy_diagnostic_note(diagnostic)
            if note not in notes and len(notes) < 50:
                notes.append(note)
            # Preserve existing schema-healing telemetry consumers while adding
            # metric-taxonomy diagnostics.
            schema_note = (
                "schema_healed:"
                f"{diagnostic.get('path')}:{diagnostic.get('raw')}"
                f"->{diagnostic.get('normalized')}"
            )
            if schema_note not in notes and len(notes) < 50:
                notes.append(schema_note)

    def _append_healing(path: str, raw: object, normalized: str) -> None:
        event = _schema_healing_event(path, raw, normalized)
        note = str(event["note"])
        healing_events.append(event)
        if note not in notes and len(notes) < 50:
            notes.append(note)

    raw_domain = problem_frame.get("domain")
    normalized_domain = _PROBLEM_DOMAIN_ALIASES.get(_enum_alias_key(raw_domain))
    if normalized_domain is not None and normalized_domain != ProblemDomain.CUSTOM.value:
        problem_frame["domain"] = normalized_domain
        _append_healing("problem_frame.domain", raw_domain, normalized_domain)
    elif (
        isinstance(raw_domain, str)
        and raw_domain.strip()
        and raw_domain not in {item.value for item in ProblemDomain}
    ):
        raw_name = raw_domain.strip()
        candidate = problem_frame.get("domain_identity")
        if candidate is None:
            candidate = PolicyDomainIdentity(name=raw_name).model_dump(mode="json")
        elif not isinstance(candidate, dict) or candidate.get("name") != raw_name:
            raise ValueError("formalizer domain and candidate identity disagree")
        problem_frame["domain_identity"] = candidate
        problem_frame["domain"] = ProblemDomain.CUSTOM.value
        _append_healing("problem_frame.domain", raw_domain, ProblemDomain.CUSTOM.value)

    for collection_name in ("hard_constraints", "soft_constraints"):
        collection = problem_frame.get(collection_name)
        if not isinstance(collection, list):
            continue
        for index, item in enumerate(collection):
            if not isinstance(item, dict):
                continue
            expected_type = "soft" if collection_name == "soft_constraints" else "hard"
            if item.get("constraint_type") != expected_type:
                raw_type = item.get("constraint_type")
                item["constraint_type"] = expected_type
                _append_healing(
                    f"problem_frame.{collection_name}[{index}].constraint_type",
                    raw_type,
                    expected_type,
                )
            if "slot_id" not in item and item.get("metric_id") is not None:
                raw_metric = item.pop("metric_id")
                item["slot_id"] = str(raw_metric)
                _append_healing(
                    f"problem_frame.{collection_name}[{index}].slot_id",
                    raw_metric,
                    item["slot_id"],
                )
            raw_bound = item.get("bound")
            if raw_bound is not None and item.get("operator") is None:
                operator = {
                    "eq": "==",
                    "equal": "==",
                    "equals": "==",
                    "gt": ">",
                    "gte": ">=",
                    "ge": ">=",
                    "lt": "<",
                    "lte": "<=",
                    "le": "<=",
                    "neq": "!=",
                    "not_equal": "!=",
                }.get(_enum_alias_key(raw_bound))
                if operator is not None:
                    item.pop("bound")
                    item["operator"] = operator
                    _append_healing(
                        f"problem_frame.{collection_name}[{index}].operator",
                        raw_bound,
                        operator,
                    )
            if "value" not in item and item.get("description") is not None:
                raw_description = item.pop("description")
                item["value"] = str(raw_description)
                _append_healing(
                    f"problem_frame.{collection_name}[{index}].value",
                    raw_description,
                    item["value"],
                )
            elif item.get("description") is not None:
                raw_description = item.pop("description")
                if raw_description is not None:
                    item_notes = [
                        str(note) for note in item.get("notes") or [] if str(note).strip()
                    ]
                    note = f"constraint_description:{raw_description}"
                    if note not in item_notes and len(item_notes) < 5:
                        item_notes.append(note)
                    item["notes"] = item_notes
                    _append_healing(
                        f"problem_frame.{collection_name}[{index}].description",
                        raw_description,
                        note,
                    )
            raw_threshold = item.get("threshold")
            if raw_threshold is not None:
                item.pop("threshold")
                if "value" not in item:
                    item["value"] = raw_threshold
                    _append_healing(
                        f"problem_frame.{collection_name}[{index}].value",
                        raw_threshold,
                        str(raw_threshold),
                    )
                else:
                    item_notes = [
                        str(note) for note in item.get("notes") or [] if str(note).strip()
                    ]
                    note = f"constraint_threshold:{raw_threshold}"
                    if note not in item_notes and len(item_notes) < 5:
                        item_notes.append(note)
                    item["notes"] = item_notes
                    _append_healing(
                        f"problem_frame.{collection_name}[{index}].threshold",
                        raw_threshold,
                        note,
                    )
            raw_scope = item.get("scope")
            if raw_scope is not None:
                item.pop("scope")
                item_notes = [str(note) for note in item.get("notes") or [] if str(note).strip()]
                note = f"constraint_scope:{raw_scope}"
                if note not in item_notes and len(item_notes) < 5:
                    item_notes.append(note)
                item["notes"] = item_notes
                _append_healing(
                    f"problem_frame.{collection_name}[{index}].scope",
                    raw_scope,
                    note,
                )

    for collection_name in ("objectives", "kpis"):
        collection = problem_frame.get(collection_name)
        if not isinstance(collection, list):
            continue
        for index, item in enumerate(collection):
            if not isinstance(item, dict):
                continue
            raw_direction = item.get("direction")
            normalized_direction = _OBJECTIVE_DIRECTION_ALIASES.get(_enum_alias_key(raw_direction))
            if normalized_direction is not None:
                item["direction"] = normalized_direction
                _append_healing(
                    f"problem_frame.{collection_name}[{index}].direction",
                    raw_direction,
                    normalized_direction,
                )
            if "metric_id" not in item:
                for alias in ("metric__id", "metricId", "metric"):
                    raw_alias = item.pop(alias, None)
                    if raw_alias is None:
                        continue
                    item["metric_id"] = str(raw_alias)
                    _append_healing(
                        f"problem_frame.{collection_name}[{index}].metric_id",
                        raw_alias,
                        item["metric_id"],
                    )
                    break
            raw_metric_id = item.get("metric_id")
            if not isinstance(raw_metric_id, str) or not raw_metric_id.strip():
                continue
            result = canonicalize_metric_id_with_diagnostics(
                raw_metric_id,
                taxonomy=active_taxonomy,
                path=f"problem_frame.{collection_name}[{index}].metric_id",
                fail_unknown=fail_unknown,
            )
            normalized_metric_id = result.metric_id
            if normalized_metric_id != raw_metric_id:
                item["metric_id"] = normalized_metric_id
                _append_diagnostics(result.diagnostics)

    problem_frame["notes"] = notes
    return healing_events


def _normalize_formalizer_payload_for_validation(
    data: Mapping[str, Any],
    *,
    taxonomy: ProductionMetricTaxonomy,
    fail_unknown_metrics: bool,
    schema_healing_mode: str,
    draft_id: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Normalize one formalizer payload and verify every audit-only repair.

    Unknown fields are removable only when Trinity itself reports their exact
    locations as ``extra_forbidden``. The stripped payload is then validated
    again in full, so removal cannot conceal an unrelated schema error.
    """

    normalized = deepcopy(dict(data))
    normalized, wrapper_events = _unwrap_trinity_root_wrapper(normalized)
    schema_healing_events = [
        *wrapper_events,
        *_normalize_problem_frame_metric_aliases_for_validation(
            normalized,
            taxonomy=taxonomy,
            fail_unknown=fail_unknown_metrics,
        ),
        *_normalize_model_spec_aliases_for_validation(normalized),
        *_normalize_policy_spec_aliases_for_validation(normalized),
    ]
    if schema_healing_events and schema_healing_mode == "strict":
        raise FormalizerSchemaValidationError(
            "LLM formalizer output required schema healing in strict mode.",
            phase="schema_healing",
            field_errors=schema_healing_events,
            draft_id=draft_id,
        )

    try:
        TrinityBundle.model_validate(normalized)
    except ValidationError as exc:
        stripped = deepcopy(normalized)
        extra_healing_events = _strip_verified_unknown_extra_fields(stripped, exc)
        if not extra_healing_events:
            raise
        if schema_healing_mode == "strict":
            raise FormalizerSchemaValidationError(
                "LLM formalizer output required schema healing in strict mode.",
                phase="schema_healing",
                field_errors=extra_healing_events,
                draft_id=draft_id,
            ) from exc
        TrinityBundle.model_validate(stripped)
        normalized = stripped
        schema_healing_events.extend(extra_healing_events)

    return normalized, schema_healing_events


def _normalize_mechanism_params(
    kind: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Canonicalize equivalent values without inventing an executable instrument."""
    normalized = _canonicalize_params(params)
    if kind in _RATE_KEYS:
        if kind == "income_tax" and any(
            key in normalized for key in ("tax_rate_reduction", "tax_relief_rate", "subsidy_rate")
        ):
            raise FormalizerSchemaValidationError(
                "income_tax: conflicting_operator",
                phase="intervention_parameters",
                field_errors=[{"path": "params", "error": "conflicting_operator"}],
            )
        keys = _RATE_KEYS[kind]
        rates = {_coerce_rate(normalized[key]) for key in keys if key in normalized}
        reason = None
        if not rates:
            reason = "missing_rate"
        elif None in rates:
            reason = "invalid_rate"
        elif len(rates) != 1:
            reason = "conflicting_rates"
        if reason is not None:
            raise FormalizerSchemaValidationError(
                f"{kind}: {reason}",
                phase="intervention_parameters",
                field_errors=[{"path": "params.rate", "error": reason}],
            )
        for alias in keys[1:]:
            normalized.pop(alias, None)
        normalized["rate"] = next(iter(rates))

    if kind == "adaptive_agent":
        _normalize_adaptive_params(normalized)

    return normalized


def _normalize_parameter_path(raw_path: Any) -> str:
    path = str(raw_path or "").strip()
    while path.startswith("params."):
        path = path.removeprefix("params.")
    return path


def _resolve_parameter_path(params: dict[str, Any], path: str) -> tuple[bool, Any]:
    if not path:
        return False, None
    current: Any = params
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return False, None
        current = current[part]
    return True, current


def _is_numeric_tunable_value(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, int | Decimal):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return False
        if text.endswith("%"):
            text = text[:-1].strip()
        try:
            Decimal(text)
        except InvalidOperation:
            return False
        return True
    if isinstance(value, dict) and value.get("_type") == "decimal":
        return _is_numeric_tunable_value(value.get("value"))
    return False


def _append_policy_note(policy_data: dict[str, Any], note: str) -> None:
    notes = list(policy_data.get("notes") or [])
    if note not in notes and len(notes) < 50:
        notes.append(note)
    policy_data["notes"] = notes


def _normalize_parameter_specs(
    policy_data: dict[str, Any],
    interventions: list[Any],
) -> None:
    interventions_by_id: dict[str, dict[str, Any]] = {}
    for intervention in interventions:
        if isinstance(intervention, dict) and isinstance(intervention.get("params"), dict):
            interventions_by_id[str(intervention.get("intervention_id") or "")] = intervention

    normalized_specs: list[dict[str, Any]] = []
    for raw_spec in list(policy_data.get("parameters") or []):
        if not isinstance(raw_spec, dict):
            continue
        spec = dict(raw_spec)
        param_id = str(spec.get("param_id") or "parameter")
        intervention_id = str(spec.get("intervention_id") or "")
        intervention = interventions_by_id.get(intervention_id)
        raw_path = spec.get("param_path")
        path = _normalize_parameter_path(raw_path)
        if intervention is None:
            _append_policy_note(
                policy_data,
                f"dropped_unresolved_parameter_spec:{param_id}:{raw_path}",
            )
            continue
        resolved, value = _resolve_parameter_path(intervention["params"], path)
        if not resolved:
            _append_policy_note(
                policy_data,
                f"dropped_unresolved_parameter_spec:{param_id}:{raw_path}",
            )
            continue
        if not _is_numeric_tunable_value(value):
            _append_policy_note(
                policy_data,
                f"dropped_non_numeric_parameter_spec:{param_id}:{path}",
            )
            continue
        spec["param_path"] = path
        spec["default_value"] = _canonicalize_param_value(value)
        normalized_specs.append(spec)

    policy_data["parameters"] = normalized_specs


def _is_valid_artifact_ref(value: Any) -> bool:
    return isinstance(value, str) and bool(_ARTIFACT_ID_RE.fullmatch(value))


def _normalize_trinity_bundle_for_linker(
    bundle: TrinityBundle,
    *,
    candidate_operator_kinds: frozenset[str] = frozenset(),
) -> TrinityBundle:
    bundle_data = bundle.model_dump(mode="python")
    policy_data = bundle_data.get("policy_spec") or {}
    interventions = policy_data.get("interventions") or []
    # Both declared and unbound operators keep their original Trinity identifiers.
    # The caller's vocabulary cannot grant execution or substitute a mechanism.
    for intervention in interventions:
        kind = intervention["kind"]
        intervention["params"] = _normalize_mechanism_params(kind, intervention["params"])
    _normalize_parameter_specs(policy_data, interventions)
    # Normalization cannot create a fiscal rule from the rate, name or
    # number of operations. Keep supplied rules for linking and review.
    return TrinityBundle.model_validate(bundle_data)


def _recorded_call_value(call: object, field: str) -> object | None:
    if isinstance(call, Mapping):
        return call.get(field)
    return getattr(call, field, None)


def trinity_bundle_formalizer_generator_path(
    bundle: TrinityBundle,
    *,
    recorded_calls: Sequence[object],
    candidate_operator_kinds: frozenset[str] = frozenset(),
) -> Literal["model_generated", "degraded_mock_fallback", "path_unrecorded"]:
    """Derive formalizer provenance from the actual recorded response window.

    A returned bundle is model-generated only when a successful formalizer call
    in the supplied window contains Trinity JSON that normalizes to that exact
    bundle. Readable but non-matching Trinity evidence is degraded; an empty or
    unusable window leaves provenance explicitly unrecorded.
    """

    expected = _normalize_trinity_bundle_for_linker(
        bundle, candidate_operator_kinds=candidate_operator_kinds
    ).model_dump(mode="json")
    readable_response_seen = False
    for call in recorded_calls:
        if _recorded_call_value(call, "role_hint") != "formalizer":
            continue
        if _recorded_call_value(call, "status") != "success":
            continue
        parsed = _recorded_call_value(call, "parsed_json")
        if not isinstance(parsed, Mapping):
            continue
        try:
            candidate_data, _ = _normalize_formalizer_payload_for_validation(
                parsed,
                taxonomy=build_production_metric_taxonomy(),
                fail_unknown_metrics=False,
                schema_healing_mode="audit",
            )
            candidate = _normalize_trinity_bundle_for_linker(
                TrinityBundle.model_validate(candidate_data),
                candidate_operator_kinds=candidate_operator_kinds,
            )
        except (ValidationError, ValueError, TypeError):
            continue
        readable_response_seen = True
        if candidate.model_dump(mode="json") == expected:
            return "model_generated"
    if readable_response_seen:
        return "degraded_mock_fallback"
    return "path_unrecorded"


def _draft_mechanism(
    item: Mapping[str, Any], index: int, draft_id: str
) -> tuple[str | None, dict[str, Any]]:
    """Resolve structured draft fields without using prose or identifiers as operators."""
    kind = item.get("kind", item.get("mechanism_type"))
    params = item.get("params", item.get("parameters", {}))
    for field, alias in (("kind", "mechanism_type"), ("params", "parameters")):
        if field in item and alias in item and item[field] != item[alias]:
            raise FormalizerSchemaValidationError(
                f"Conflicting draft fields: {field} and {alias}",
                phase="draft_interventions",
                field_errors=[{"path": f"interventions[{index}].{field}", "error": "conflict"}],
                draft_id=draft_id,
            )
    if not isinstance(params, dict):
        raise FormalizerSchemaValidationError(
            "Draft intervention parameters must be an object.",
            phase="draft_interventions",
            field_errors=[{"path": f"interventions[{index}].params", "error": "invalid_params"}],
            draft_id=draft_id,
        )
    # Keep out-of-schema terms visible to the linker and runtime validator.
    # A label such as target_population cannot authorize the default all-selector.
    params = dict(params)
    for key in sorted(item.keys() - _DRAFT_FIELDS):
        if key in params and params[key] != item[key]:
            raise FormalizerSchemaValidationError(
                "Conflicting intervention terms.",
                phase="draft_interventions",
                field_errors=[{"path": f"interventions[{index}].{key}", "error": "conflict"}],
                draft_id=draft_id,
            )
        params[key] = item[key]
    if not isinstance(kind, str) or not kind.strip():
        return None, _canonicalize_params(params)
    kind, params = _operator_identity(kind, params, index=index, draft_id=draft_id)
    return kind, _normalize_mechanism_params(kind, params)


def _require_resolved_target(params: Mapping[str, Any], index: int, draft_id: str) -> None:
    """Keep an unresolved population in the draft, outside executable selectors.

    Repeating a population label in parameters does not demonstrate a mapping
    to any selector, even when a model proposes a narrower-looking predicate.
    A new version can supply a structured target after scope resolution.
    """
    if "target_population" in params:
        raise FormalizerSchemaValidationError(
            "Population scope requires an explicit, resolved target.",
            phase="draft_interventions",
            field_errors=[
                {
                    "path": f"interventions[{index}].params.target_population",
                    "error": "unresolved_target_population",
                }
            ],
            draft_id=draft_id,
        )


def _check_draft_interventions(draft: DraftResult, bundle: TrinityBundle) -> None:
    """Reconcile explicit terms with the model response before returning a candidate."""
    actions = bundle.policy_spec.interventions
    draft_items, expected_ids, expected_prerequisites = _draft_program_relations(draft)

    def conflict(path: str) -> None:
        raise FormalizerSchemaValidationError(
            "Model response changed a declared intervention.",
            phase="draft_interventions",
            field_errors=[{"path": f"policy_spec.interventions{path}", "error": "draft_conflict"}],
            draft_id=draft.draft_id,
        )

    if len(actions) != len(draft_items):
        conflict("")
    ordered_program = any(expected_prerequisites)
    for index, (raw, action, expected_id, expected_needs) in enumerate(
        zip(draft_items, actions, expected_ids, expected_prerequisites, strict=True)
    ):
        if ordered_program and action.intervention_id != expected_id:
            conflict(f"[{index}].intervention_id")
        if action.execution_prerequisites != expected_needs:
            conflict(f"[{index}].execution_prerequisites")
        kind, params = _draft_mechanism(raw, index, draft.draft_id)
        if kind is not None and kind != action.kind:
            conflict(f"[{index}].kind")
        for key, value in params.items():
            if key not in action.params or to_canonical_bytes(
                action.params[key]
            ) != to_canonical_bytes(value):
                conflict(f"[{index}].params.{key}")
        _require_resolved_target(action.params, index, draft.draft_id)
        # A declared mechanism may accept optional parameters that would change
        # behavior. An unbound proposal can still describe candidate effect paths.
        if action.kind in DEFAULT_MECHANISM_REGISTRY.mechanisms:
            added = action.params.keys() - params.keys()
            if added:
                conflict(f"[{index}].params.{min(added)}")
        if "notes" in raw:
            notes = raw["notes"]
            if not isinstance(notes, (list, tuple)) or any(
                note not in action.notes for note in notes
            ):
                conflict(f"[{index}].notes")
        # Only compare structured fields the draft actually supplied. A generated
        # label is not an instruction to change the target or execution order.
        declared = {
            key: raw[key]
            for key in TrinityInterventionSpec.model_fields
            if key in raw
            and key not in {"kind", "params", "notes", "intervention_id", "execution_prerequisites"}
        }
        try:
            expected = TrinityInterventionSpec.model_validate(
                {**action.model_dump(mode="python"), **declared}
            )
        except ValidationError as exc:
            raise FormalizerSchemaValidationError(
                "Invalid declared intervention terms.",
                phase="draft_interventions",
                field_errors=[
                    {"path": f"policy_spec.interventions[{index}]", "error": "invalid_terms"}
                ],
                draft_id=draft.draft_id,
            ) from exc
        for key in declared:
            if key == "schedule":
                if schedule_range(expected.schedule) != schedule_range(action.schedule):
                    conflict(f"[{index}].schedule")
            elif getattr(expected, key) != getattr(action, key):
                conflict(f"[{index}].{key}")


def _require_single_program_draft(draft: DraftResult) -> None:
    """Keep every declared group or unresolved condition on the comparison path."""
    if draft.composition_proposal is not None:
        raise FormalizerSchemaValidationError(
            "A proposed relation must be reviewed before choosing a program.",
            phase="draft_candidate_composition",
            field_errors=[{"path": "composition_proposal", "error": "program_review_required"}],
            draft_id=draft.draft_id,
        )


def _draft_program_relations(
    draft: DraftResult,
) -> tuple[list[dict[str, Any]], list[str], list[list[str]]]:
    """Resolve explicit ordered action references to canonical policy IDs.

    The draft may use its declared source ID or display name as a prerequisite
    reference. Ambiguous, unknown, duplicate, and self references are refused.
    No relation is inferred from prose or the order of the intervention list.
    """
    items: list[dict[str, Any]] = []
    intervention_ids: list[str] = []
    aliases: dict[str, set[str]] = {}
    used_intervention_ids: set[str] = set()

    def invalid(index: int, field: str, reason: str) -> NoReturn:
        raise FormalizerSchemaValidationError(
            "The draft contains an unsupported or unresolved program relation.",
            phase="draft_intervention_composition",
            field_errors=[{"path": f"interventions[{index}].{field}", "error": reason}],
            draft_id=draft.draft_id,
        )

    for index, raw_item in enumerate(draft.interventions):
        try:
            item = dict(raw_item)
        except (TypeError, ValueError):
            invalid(index, "", "invalid_intervention_object")

        for field in sorted(_UNSUPPORTED_DRAFT_COMPOSITION_FIELDS):
            if field not in item:
                continue
            value = item[field]
            if value is not None and value != "" and value != [] and value != {}:
                invalid(index, field, "unsupported_program_composition")

        if "unsupported_composition" in item:
            unsupported = item["unsupported_composition"]
            if not isinstance(unsupported, list) or any(
                not isinstance(value, str) or not value.strip() for value in unsupported
            ):
                invalid(index, "unsupported_composition", "invalid_limitation_marker")
            if unsupported:
                invalid(index, "unsupported_composition", "unsupported_program_composition")

        raw_intervention_id = str(
            item.get("intervention_id") or item.get("name") or f"intervention_{index + 1}"
        )
        canonical_id = _unique_id(
            _normalize_id(raw_intervention_id, prefix="intervention"),
            used_intervention_ids,
            prefix="intervention",
            discriminator=f"{index}:{raw_intervention_id}:{item.get('description', '')}",
        )
        items.append(item)
        intervention_ids.append(canonical_id)

        source_aliases = [canonical_id, raw_intervention_id]
        for name in (item.get("intervention_id"), item.get("name")):
            if isinstance(name, str) and name:
                source_aliases.append(name)
        for alias in source_aliases:
            normalized_alias = alias.strip()
            if normalized_alias:
                aliases.setdefault(normalized_alias, set()).add(canonical_id)

    prerequisites: list[list[str]] = []
    for index, item in enumerate(items):
        raw_refs = item.get("execution_prerequisites", [])
        if not isinstance(raw_refs, list):
            invalid(index, "execution_prerequisites", "invalid_prerequisite_list")
        resolved: list[str] = []
        for raw_ref in raw_refs:
            if not isinstance(raw_ref, str) or not raw_ref or raw_ref != raw_ref.strip():
                invalid(index, "execution_prerequisites", "invalid_prerequisite_reference")
            matches = aliases.get(raw_ref, set())
            if not matches:
                invalid(index, "execution_prerequisites", "unknown_prerequisite_reference")
            if len(matches) != 1:
                invalid(index, "execution_prerequisites", "ambiguous_prerequisite_reference")
            (canonical_ref,) = tuple(matches)
            if canonical_ref == intervention_ids[index]:
                invalid(index, "execution_prerequisites", "self_prerequisite_reference")
            if canonical_ref in resolved:
                invalid(index, "execution_prerequisites", "duplicate_prerequisite_reference")
            resolved.append(canonical_ref)
        prerequisites.append(resolved)

    graph = dict(zip(intervention_ids, prerequisites, strict=True))
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        invalid(
            intervention_ids.index(exc.args[1][0]),
            "execution_prerequisites",
            "cyclic_prerequisites",
        )
    return items, intervention_ids, prerequisites


def _draft_interventions_to_policy_spec(
    draft: DraftResult,
    *,
    policy_id: str,
    schema_version: str,
) -> PolicySpec:
    interventions: list[TrinityInterventionSpec] = []
    params_specs: list[ParameterSpec] = []
    items, intervention_ids, prerequisites = _draft_program_relations(draft)

    for idx, (item, intervention_id, execution_prerequisites) in enumerate(
        zip(items, intervention_ids, prerequisites, strict=True)
    ):
        kind, params = _draft_mechanism(item, idx, draft.draft_id)
        _require_resolved_target(params, idx, draft.draft_id)
        if not kind:
            raise FormalizerSchemaValidationError(
                "Draft intervention has no declared mechanism.",
                phase="draft_interventions",
                field_errors=[{"path": f"interventions[{idx}].kind", "error": "missing_kind"}],
                draft_id=draft.draft_id,
            )
        notes = list(item.get("notes") or [])
        if item.get("description"):
            notes.append(str(item["description"]).strip())
        fields = {
            key: item[key]
            for key in TrinityInterventionSpec.model_fields
            if key in item and key != "execution_prerequisites"
        }
        if "execution_prerequisites" in item:
            fields["execution_prerequisites"] = execution_prerequisites
        intervention = TrinityInterventionSpec.model_validate(
            {
                **fields,
                "intervention_id": intervention_id,
                "kind": kind,
                "target": item.get("target", _default_target()),
                "schedule": item.get("schedule", _default_schedule()),
                "params": params,
                "notes": notes,
            }
        )
        interventions.append(intervention)

        for param_key, param_value in intervention.params.items():
            if not _is_numeric_tunable_value(param_value):
                continue
            param_id = _normalize_id(f"{intervention_id}_{param_key}", prefix="param")
            params_specs.append(
                ParameterSpec(
                    param_id=param_id,
                    intervention_id=intervention_id,
                    param_path=str(param_key),
                    default_value=param_value,
                )
            )

    policy_schema_version = (
        ORDERED_POLICY_SPEC_SCHEMA_VERSION if any(prerequisites) else schema_version
    )
    return PolicySpec(
        schema_version=policy_schema_version,
        policy_id=policy_id,
        interventions=interventions,
        parameters=params_specs,
        labels=["scientist", "trinity"],
        description=draft.rationale or None,
        notes=[] if interventions else ["formalizer_no_interventions_proposed"],
    )


def _build_trinity_bundle_from_draft(draft: DraftResult, *, schema_version: str) -> TrinityBundle:
    digest = truncated_hash(draft.draft_id, length=10)
    problem_id = _normalize_id(draft.problem_frame_ref or f"problem_{digest}", prefix="problem")
    policy_id = _normalize_id(f"policy_{digest}", prefix="policy")
    model_id = _normalize_id(f"model_{digest}", prefix="model")

    problem_frame = TrinityProblemFrame(
        schema_version=schema_version,
        problem_id=problem_id,
        domain=_infer_domain(draft.narrative),
        # A draft references its frame but supplies no selected metric or
        # direction. Leave the gap visible to the structure critic.
        objectives=[],
        hard_constraints=[],
        soft_constraints=[],
        narrative=draft.narrative,
        labels=["scientist", "trinity"],
        notes=["formalizer_domain_not_declared_in_draft"],
    )

    assumptions: list[AssumptionSpec] = []
    policy_spec = _draft_interventions_to_policy_spec(
        draft,
        policy_id=policy_id,
        schema_version=schema_version,
    )

    if draft.rationale:
        assumptions.append(
            AssumptionSpec(
                assumption_id="assumption_rationale",
                assumption_type=AssumptionType.STRUCTURAL,
                description=draft.rationale[:500],
            )
        )

    model_spec = ModelSpec(
        schema_version=schema_version,
        model_id=model_id,
        data_snapshot_ref=ZERO_ARTIFACT_REF,
        agent_config=AgentConfig(total_agents=1000, max_agents=1000),
        assumptions=assumptions,
        environment_config=EnvironmentConfig(random_seed=42, stochastic=True),
        labels=["scientist", "trinity"],
    )

    bundle = TrinityBundle(
        schema_version=schema_version,
        problem_frame=problem_frame,
        policy_spec=policy_spec,
        model_spec=model_spec,
    )
    return _normalize_trinity_bundle_for_linker(bundle)


def _to_trinity(ir: Any, *, schema_version: str = "1.0") -> TrinityBundle:
    if isinstance(ir, TrinityBundle):
        if ir.schema_version == schema_version:
            return ir
        return ir.model_copy(update={"schema_version": schema_version})

    raise TypeError(f"Unsupported IR type for Trinity conversion: {type(ir)}")


class MockFormalizerAgent:
    """Mock implementation of FormalizerAgent for tests and fallback paths."""

    def __init__(self) -> None:
        self._formalization_count: int = 0
        self._repair_count: int = 0

    async def formalize(
        self,
        draft: DraftResult,
        *,
        schema_version: str = "1.0",
    ) -> TrinityBundle:
        if not draft.draft_id:
            raise ValueError("Draft must have a valid draft_id")

        _require_single_program_draft(draft)
        self._formalization_count += 1
        return _build_trinity_bundle_from_draft(draft, schema_version=schema_version)

    async def repair_ir(
        self,
        ir: TrinityBundle,
        errors: list[str],
        *,
        hint: str | None = None,
    ) -> TrinityBundle:
        self._repair_count += 1

        bundle = _to_trinity(ir)
        bundle_data = bundle.model_dump(mode="python")

        lowered_errors = " ".join(error.lower() for error in errors)
        if "data_snapshot_ref" in lowered_errors or not bundle_data["model_spec"].get(
            "data_snapshot_ref"
        ):
            bundle_data["model_spec"]["data_snapshot_ref"] = ZERO_ARTIFACT_REF
        if hint:
            notes = list(bundle_data["policy_spec"].get("notes") or [])
            notes.append(f"repair_hint: {hint}")
            bundle_data["policy_spec"]["notes"] = notes

        repaired = _normalize_trinity_bundle_for_linker(TrinityBundle.model_validate(bundle_data))
        return repaired

    async def validate_structure(
        self,
        ir: TrinityBundle,
    ) -> tuple[bool, list[str]]:
        errors: list[str] = []

        try:
            bundle = _to_trinity(ir)
            if not bundle.problem_frame.problem_id:
                errors.append("Missing problem_frame.problem_id")
            if not bundle.policy_spec.interventions:
                errors.append("No interventions defined")
            if not bundle.model_spec.data_snapshot_ref:
                errors.append("Missing model_spec.data_snapshot_ref")
        except (AttributeError, TypeError, ValidationError, ValueError) as exc:
            envelope = emit_degraded_path(
                component="agent.formalizer",
                operation="validate_structure",
                reason="structure_validation_failed",
                exc=exc,
                log=logger,
            )
            errors.append(f"Validation error: {envelope['message']}")

        return len(errors) == 0, errors

    @property
    def formalization_count(self) -> int:
        return self._formalization_count

    @property
    def repair_count(self) -> int:
        return self._repair_count

    def reset(self) -> None:
        self._formalization_count = 0
        self._repair_count = 0


class LLMFormalizerAgent:
    """Formalize LLM output as Trinity.

    An unbound candidate caller can supply exact operator kinds to retain
    during normalization. The declared kinds confer no execution authority.
    """

    MAX_RETRIES = 2

    def __init__(
        self,
        llm_client: Any,
        model_name: str | None = None,
        *,
        method_catalog_snapshot: dict[str, Any] | None = None,
        enable_response_healing: bool = False,
        schema_healing_mode: str | None = None,
        metric_taxonomy: ProductionMetricTaxonomy | None = None,
        fail_unknown_metrics: bool = False,
        candidate_operator_kinds: frozenset[str] = frozenset(),
    ) -> None:
        if llm_client is not None and not isinstance(llm_client, TracedLLMClient):
            self._llm = TracedLLMClient(llm_client, model_name=model_name)
        else:
            self._llm = llm_client
        # The active profile may have lowered the limit since module import.
        self.MAX_RETRIES = _resolve_formalizer_retries()
        self._fallback = MockFormalizerAgent()
        self._method_catalog_snapshot = dict(method_catalog_snapshot or {})
        self._enable_response_healing = bool(enable_response_healing)
        self._schema_healing_mode = _resolve_schema_healing_mode(schema_healing_mode)
        self._metric_taxonomy = metric_taxonomy or build_production_metric_taxonomy()
        self._fail_unknown_metrics = bool(fail_unknown_metrics)
        self._candidate_operator_kinds = candidate_operator_kinds
        self._timeout_s = resolve_agent_llm_timeout_s(
            "POLISYOS_FORMALIZER_LLM_TIMEOUT_S",
            default=60.0,
        )
        self._last_schema_healing_events: tuple[dict[str, Any], ...] = ()

    def _has_owned_managed_transport(self, request_args: dict[str, Any]) -> bool:
        """Return whether this exact issued N4 request has a managed transport."""
        if type(self._llm) is not TracedLLMClient:
            return False
        return has_managed_prepared_producer_request(self._llm, request_args)

    def set_method_catalog_snapshot(self, payload: dict[str, Any] | None) -> None:
        self._method_catalog_snapshot = dict(payload or {})

    @property
    def schema_healing_events(self) -> tuple[dict[str, Any], ...]:
        """Return audited normalizations from the most recent successful call."""

        return tuple(dict(item) for item in self._last_schema_healing_events)

    async def formalize(
        self,
        draft: DraftResult,
        *,
        schema_version: str = "1.0",
    ) -> TrinityBundle:
        self._last_schema_healing_events = ()
        if schema_version != TRINITY_BUNDLE_SCHEMA_VERSION:
            raise FormalizerSchemaValidationError(
                "Unsupported Trinity schema version.",
                phase="schema_validation",
                field_errors=[{"path": "schema_version", "error": "unsupported_version"}],
                draft_id=draft.draft_id,
            )
        _require_single_program_draft(draft)
        _draft_program_relations(draft)
        if not draft.interventions:
            # An empty proposal needs clarification. A model response cannot
            # reintroduce actions explicitly removed during consolidation.
            return await self._fallback.formalize(draft, schema_version=schema_version)
        prompt = get_formalizer_prompt(method_catalog_snapshot=self._method_catalog_snapshot)

        user_message = f"""
DRAFT TO FORMALIZE:
{draft.narrative}

PROPOSED INTERVENTIONS:
{json.dumps(draft.interventions, indent=2)}

RATIONALE:
{draft.rationale}

Generate a valid TrinityBundle v{schema_version} JSON.
"""

        last_error: str | None = None
        last_schema_error: str | None = None
        for attempt in range(self.MAX_RETRIES + 1):
            attempt_message = user_message
            if last_error and attempt > 0:
                attempt_message += (
                    f"\n\nPREVIOUS ERROR (attempt {attempt}):\n{last_error}\n"
                    "Please fix and try again."
                )

            managed_transport = False
            try:
                request_args = _request_args(
                    self._llm,
                    stage="formalizer",
                    instance="formalize",
                    attempt=attempt,
                    system=prompt,
                    user=attempt_message,
                    response_format={"type": "json_object"},
                    plugins=(
                        [{"id": "response-healing"}] if self._enable_response_healing else None
                    ),
                    timeout=self._timeout_s,
                )
                managed_transport = self._has_owned_managed_transport(request_args)
                if managed_transport:
                    response = await self._llm.generate(**request_args)
                else:
                    response = await asyncio.wait_for(
                        self._llm.generate(**request_args),
                        timeout=self._timeout_s + 5.0,
                    )
            except LLMManagedProducerOutcomeError:
                raise
            except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
                if managed_transport:
                    raise LLMManagedProducerOutcomeError("managed_transport_failed") from exc
                envelope = emit_degraded_path(
                    component="agent.formalizer",
                    operation="formalize",
                    reason="llm_call_failed",
                    exc=exc,
                    details={"attempt": attempt + 1, "draft_id": draft.draft_id},
                    log=logger,
                )
                last_error = f"LLM call failed: {envelope['message']}"
                continue

            content = response.content if hasattr(response, "content") else str(response)

            try:
                data = extract_llm_json_object(content)
                normalized_data, schema_healing_events = (
                    _normalize_formalizer_payload_for_validation(
                        data,
                        taxonomy=self._metric_taxonomy,
                        fail_unknown_metrics=self._fail_unknown_metrics,
                        schema_healing_mode=self._schema_healing_mode,
                        draft_id=draft.draft_id,
                    )
                )
                bundle = TrinityBundle.model_validate(normalized_data)
                normalized_bundle = _normalize_trinity_bundle_for_linker(
                    bundle, candidate_operator_kinds=self._candidate_operator_kinds
                )
                _check_draft_interventions(draft, normalized_bundle)
                self._last_schema_healing_events = tuple(schema_healing_events)
                return normalized_bundle
            except FormalizerSchemaValidationError:
                raise
            except (json.JSONDecodeError, ValidationError, ValueError, TypeError) as exc:
                if managed_transport:
                    raise FormalizerSchemaValidationError(
                        "Managed LLM formalizer response failed TrinityBundle validation.",
                        phase="schema_validation",
                        field_errors=[{"path": "TrinityBundle", "error": str(exc)}],
                        draft_id=draft.draft_id,
                    ) from exc
                last_error = str(exc)
                last_schema_error = str(exc)

        if self._schema_healing_mode == "strict" and last_schema_error:
            raise FormalizerSchemaValidationError(
                "LLM formalizer output failed TrinityBundle schema validation in strict mode.",
                phase="schema_validation",
                field_errors=[{"path": "TrinityBundle", "error": last_schema_error}],
                draft_id=draft.draft_id,
            )

        # Fallback to deterministic formalizer if LLM output is unusable.
        emit_degraded_path(
            component="agent.formalizer",
            operation="formalize",
            reason="deterministic_fallback",
            message=last_error or "LLM formalization did not yield a valid TrinityBundle",
            error_type="FormalizerFallback",
            details={"draft_id": draft.draft_id, "max_retries": self.MAX_RETRIES},
            log=logger,
        )
        return await self._fallback.formalize(
            draft,
            schema_version=schema_version,
        )

    async def repair_ir(
        self,
        ir: TrinityBundle,
        errors: list[str],
        *,
        hint: str | None = None,
    ) -> TrinityBundle:
        return await self._fallback.repair_ir(
            ir,
            errors,
            hint=hint,
        )

    async def validate_structure(
        self,
        ir: TrinityBundle,
    ) -> tuple[bool, list[str]]:
        return await self._fallback.validate_structure(ir)


_SAMPLE_DRAFT_NARRATIVE = "Mock policy to reduce poverty through targeted subsidies"


def create_mock_draft(
    *,
    draft_id: str | None = None,
    problem_frame_ref: str = "pf_mock",
    narrative: str = _SAMPLE_DRAFT_NARRATIVE,
    interventions: list[dict[str, Any]] | None = None,
) -> DraftResult:
    """Create a sample proposal, preserving an explicitly empty action list."""
    import uuid

    if interventions is None and narrative == _SAMPLE_DRAFT_NARRATIVE:
        interventions = [
            {
                "kind": "tax_subsidy",
                "target": _default_target(),
                "schedule": _default_schedule(),
                "params": {"rate": "0.1"},
            }
        ]
    return DraftResult(
        draft_id=draft_id or f"draft_{uuid.uuid4().hex[:8]}",
        problem_frame_ref=problem_frame_ref,
        narrative=narrative,
        interventions=interventions if interventions is not None else [],
        rationale="Mock rationale for testing",
        confidence=0.85,
        created_at=datetime.now(UTC),
    )


def _verify_protocol() -> None:
    agent = MockFormalizerAgent()
    if not isinstance(agent, FormalizerAgent):
        raise TypeError("MockFormalizerAgent does not implement FormalizerAgent protocol")


_verify_protocol()
