"""Binding-resolution diagnostics and synthetic validation payloads."""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

from ..identity import (
    _normalize_identity_key as _normalize_identity_key,
)
from ..identity import (
    _numeric_identity_aliases as _numeric_identity_aliases,
)
from ..identity import (
    _resolve_agent_id as _resolve_agent_id,
)
from ..identity import (
    _resolve_agent_lookup as _resolve_agent_lookup,
)
from ..identity import (
    _unique_lookup_target as _unique_lookup_target,
)
from .common import (
    _coerce_string_series,
    _ensure_agent_numeric_columns,
    _sanitize_numeric_series,
)
from .io import _read_parquet_frame

if TYPE_CHECKING:
    from collections.abc import Sequence

    from polisyos.data_forge.domains.ukraine.models import BuildRootConfig
    from polisyos.ir import ObservationFamily


def _int_env(name: str, default: int) -> int:
    """Read a positive integer tuning value from the environment."""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(1, value)


def _normalize_name_key(value: object) -> str | None:
    text = str(value or "").strip().upper()
    if not text:
        return None
    replacements = {
        "ТОВАРИСТВО З ОБМЕЖЕНОЮ ВІДПОВІДАЛЬНІСТЮ": "ТОВ",  # noqa: RUF001
        "ПРИВАТНЕ ПІДПРИЄМСТВО": "ПП",
        "ФІЗИЧНА ОСОБА ПІДПРИЄМЕЦЬ": "ФОП",
        "ФІЗИЧНА ОСОБА-ПІДПРИЄМЕЦЬ": "ФОП",
        "КОМУНАЛЬНЕ НЕКОМЕРЦІЙНЕ ПІДПРИЄМСТВО": "КНП",
        "КОМУНАЛЬНЕ ПІДПРИЄМСТВО": "КП",
        "ДЕРЖАВНЕ ПІДПРИЄМСТВО": "ДП",
    }
    for src, dst in replacements.items():
        text = text.replace(src, dst)
    text = re.sub(r"[\"'`«»“”„]+", " ", text)
    text = re.sub(r"[^0-9A-ZА-ЯІЇЄҐ ]+", " ", text)  # noqa: RUF001
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def _optional_context_text(value: object) -> str | None:
    """Return a non-empty scalar context value, preserving missing as unknown."""
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    return text or None


def _source_record_hash_list(value: object) -> list[str]:
    """Return supplied source hashes with multiplicity and deterministic order."""
    if not isinstance(value, (list, tuple, np.ndarray)):
        return []
    return sorted(text for item in value if (text := _optional_context_text(item)) is not None)


def _registry_name_candidates(
    agent_registry: pd.DataFrame,
    *,
    allowed_name_keys: set[str] | None = None,
) -> dict[str, list[dict[str, str]]]:
    """Retain all distinct registry alternatives in a stable order for review."""
    if "name" not in agent_registry.columns or "agent_id" not in agent_registry.columns:
        return {}
    frame = agent_registry.copy()
    for column in ("registration_code", "region_code"):
        if column not in frame.columns:
            frame[column] = None
    frame = frame[["agent_id", "registration_code", "region_code", "name"]]
    frame["name_key"] = frame["name"].map(_normalize_name_key)
    frame = frame.dropna(subset=["name_key", "agent_id"])
    if allowed_name_keys is not None:
        normalized_keys = {str(item).strip() for item in allowed_name_keys if str(item).strip()}
        if not normalized_keys:
            return {}
        frame = frame[frame["name_key"].astype("string").isin(normalized_keys)]
    if frame.empty:
        return {}
    columns = ["agent_id", "registration_code", "region_code", "name"]
    frame = frame.copy()
    for column in columns:
        frame[column] = frame[column].map(_optional_context_text).fillna("")
    frame = frame[frame["agent_id"] != ""].drop_duplicates().sort_values(["name_key", *columns])
    return {
        str(key): group[columns].to_dict("records")
        for key, group in frame.groupby("name_key", sort=False)
    }


def _build_unique_name_lookup(
    agent_registry: pd.DataFrame,
    *,
    allowed_name_keys: set[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Expose only single-scope names to legacy diagnostic consumers."""
    grouped = _registry_name_candidates(agent_registry, allowed_name_keys=allowed_name_keys)
    return {
        key: rows[0]
        for key, rows in grouped.items()
        if len({(row["agent_id"], row["registration_code"], row["region_code"]) for row in rows})
        == 1
    }


def _known_region(value: object) -> str | None:
    text = _optional_context_text(value)
    return None if not text or text.casefold() in {"unknown", "not_established", "n/a"} else text


def _extract_unresolved_identity_rows(
    frame: pd.DataFrame,
    *,
    raw_column: str,
    resolved_column: str,
    family: ObservationFamily,
    source_id: str,
    weight_column: str | None = None,
    name_column: str | None = None,
    region_column: str | None = None,
    period_column: str = "period_id",
) -> pd.DataFrame:
    if raw_column not in frame.columns:
        return pd.DataFrame(
            columns=[
                "raw_registration_code",
                "normalized_raw_registration_code",
                "source_family",
                "source_id",
                "source_snapshot_id",
                "source_record_hashes",
                "counterparty_name",
                "counterparty_name_key",
                "region_code",
                "period_id",
                "amount_weight",
                "observation_count",
            ]
        )

    raw_series = _coerce_string_series(frame, raw_column)
    resolved_series = _coerce_string_series(frame, resolved_column)
    period_series = (
        _coerce_string_series(frame, period_column, fill="")
        if period_column in frame.columns
        else pd.Series([""] * len(frame))
    )
    weight_series = (
        pd.to_numeric(frame[weight_column], errors="coerce").fillna(1.0)
        if weight_column and weight_column in frame.columns
        else pd.Series([1.0] * len(frame), index=frame.index, dtype=float)
    )
    name_series = (
        _coerce_string_series(frame, name_column, fill="")
        if name_column and name_column in frame.columns
        else pd.Series([""] * len(frame), index=frame.index, dtype="string")
    )
    region_series = (
        _coerce_string_series(frame, region_column, fill="")
        if region_column and region_column in frame.columns
        else pd.Series([""] * len(frame), index=frame.index, dtype="string")
    )
    snapshot_series = _coerce_string_series(frame, "source_snapshot_id", fill="")
    record_hash_series = _coerce_string_series(frame, "record_hash", fill="")

    rows: list[dict[str, Any]] = []
    for (
        raw_value,
        resolved_value,
        period_id,
        weight,
        counterparty_name,
        region_code,
        snapshot_id,
        record_hash,
    ) in zip(
        raw_series,
        resolved_series,
        period_series,
        weight_series,
        name_series,
        region_series,
        snapshot_series,
        record_hash_series,
        strict=False,
    ):
        normalized = _normalize_identity_key(raw_value)
        if not normalized or str(resolved_value).strip():
            continue
        rows.append(
            {
                "raw_registration_code": str(raw_value).strip(),
                "normalized_raw_registration_code": normalized,
                "source_family": family.value,
                "source_id": source_id,
                "source_snapshot_id": str(snapshot_id).strip() or None,
                "source_record_hashes": (
                    [str(record_hash).strip()] if str(record_hash).strip() else []
                ),
                "counterparty_name": str(counterparty_name).strip() or None,
                "counterparty_name_key": _normalize_name_key(counterparty_name),
                "region_code": str(region_code).strip() or None,
                "period_id": str(period_id).strip() or None,
                "amount_weight": float(max(float(weight), 0.0)),
                "observation_count": 1,
            }
        )
    if not rows:
        return pd.DataFrame(
            columns=[
                "raw_registration_code",
                "normalized_raw_registration_code",
                "source_family",
                "source_id",
                "source_snapshot_id",
                "source_record_hashes",
                "counterparty_name",
                "counterparty_name_key",
                "region_code",
                "period_id",
                "amount_weight",
                "observation_count",
            ]
        )
    unresolved = pd.DataFrame.from_records(rows)
    return unresolved.groupby(
        [
            "raw_registration_code",
            "normalized_raw_registration_code",
            "source_family",
            "source_id",
            "source_snapshot_id",
            "counterparty_name",
            "counterparty_name_key",
            "region_code",
            "period_id",
        ],
        dropna=False,
        as_index=False,
    ).agg(
        amount_weight=("amount_weight", "sum"),
        observation_count=("observation_count", "sum"),
        source_record_hashes=(
            "source_record_hashes",
            lambda values: sorted(item for hashes in values for item in hashes),
        ),
    )


def _build_identity_bridge_seed_lookup(build_root: BuildRootConfig) -> pd.DataFrame:
    seed_path = build_root.manifests_dir / "edr_identity_bridge_seed.parquet"
    columns = [
        "raw_registration_code",
        "normalized_raw_registration_code",
        "agent_id",
        "match_method",
        "match_confidence",
    ]
    if not seed_path.exists():
        return pd.DataFrame(columns=columns)
    frame = _read_parquet_frame(seed_path)
    if frame.empty:
        return pd.DataFrame(columns=columns)
    raw_column = (
        "raw_registration_code"
        if "raw_registration_code" in frame.columns
        else "normalized_raw_registration_code"
    )
    frame["raw_registration_code"] = frame[raw_column].map(_optional_context_text)
    frame["normalized_raw_registration_code"] = frame["raw_registration_code"].map(
        lambda value: _normalize_identity_key(value) if value else ""
    )
    frame["agent_id"] = frame["agent_id"].map(_optional_context_text)
    frame = frame.loc[
        frame["normalized_raw_registration_code"].ne("") & frame["agent_id"].notna()
    ].copy()
    if "match_method" not in frame.columns:
        frame["match_method"] = "manual_seed"
    if "match_confidence" not in frame.columns:
        frame["match_confidence"] = 1.0
    frame["match_method"] = frame["match_method"].map(_optional_context_text)
    frame["match_confidence"] = frame["match_confidence"].map(_optional_context_text)
    return frame[columns].drop_duplicates()


def _filter_identity_bridge_inputs(
    unresolved_rows: pd.DataFrame,
    seed_frame: pd.DataFrame,
) -> pd.DataFrame:
    if unresolved_rows.empty:
        return unresolved_rows.copy()
    filtered = unresolved_rows.copy()
    name_keys = (
        filtered.get("counterparty_name_key", pd.Series(dtype="string"))
        .fillna("")
        .astype("string")
        .str.strip()
    )
    has_name = name_keys.ne("")
    if seed_frame.empty:
        return filtered.loc[has_name].copy()
    seeded_codes = set(seed_frame["normalized_raw_registration_code"].astype("string"))
    normalized_codes = (
        filtered.get("normalized_raw_registration_code", pd.Series(dtype="string"))
        .fillna("")
        .astype("string")
        .str.strip()
    )
    has_seed = normalized_codes.isin(seeded_codes)
    return filtered.loc[has_name | has_seed].copy()


def _build_edr_identity_bridge(
    *,
    build_root: BuildRootConfig,
    agent_registry: pd.DataFrame,
    unresolved_rows: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    """Emit review candidates while keeping all identity promotion unimplemented."""
    seed_frame = _build_identity_bridge_seed_lookup(build_root)
    unresolved_frame = _filter_identity_bridge_inputs(unresolved_rows, seed_frame)
    requested_name_keys = {
        str(value).strip()
        for value in unresolved_frame.get("counterparty_name_key", pd.Series(dtype="string"))
        .fillna("")
        .astype("string")
        .tolist()
        if str(value).strip()
    }
    name_candidates = _registry_name_candidates(
        agent_registry,
        allowed_name_keys=requested_name_keys,
    )

    candidate_rows: list[dict[str, Any]] = []
    for row in unresolved_frame.itertuples(index=False):
        raw_code = _optional_context_text(getattr(row, "raw_registration_code", None))
        normalized_code = _optional_context_text(
            getattr(row, "normalized_raw_registration_code", None)
        ) or (_normalize_identity_key(raw_code) if raw_code else "")
        if not normalized_code:
            continue
        counterparty_name = _optional_context_text(getattr(row, "counterparty_name", None))
        name_key = _optional_context_text(getattr(row, "counterparty_name_key", None)) or (
            _normalize_name_key(counterparty_name) if counterparty_name else None
        )
        region_code = _optional_context_text(getattr(row, "region_code", None))
        period_id = _optional_context_text(getattr(row, "period_id", None))
        source_family = _optional_context_text(getattr(row, "source_family", None))
        source_id = _optional_context_text(getattr(row, "source_id", None))
        source_snapshot_id = _optional_context_text(getattr(row, "source_snapshot_id", None))
        source_record_hashes = _source_record_hash_list(getattr(row, "source_record_hashes", ()))
        weight = float(getattr(row, "amount_weight", 0.0) or 0.0)
        observations = int(getattr(row, "observation_count", 0) or 0)
        alternatives = name_candidates.get(name_key or "", [])
        for candidate in alternatives:
            candidate_region = _known_region(candidate.get("region_code"))
            if not _known_region(region_code) or not candidate_region:
                territory_status = "unknown"
                region_match: bool | None = None
            else:
                region_match = region_code == candidate_region
                territory_status = "same" if region_match else "different"
            candidate_rows.append(
                {
                    "raw_registration_code": raw_code,
                    "normalized_raw_registration_code": normalized_code,
                    "counterparty_name": counterparty_name,
                    "counterparty_name_key": name_key,
                    "source_family": source_family,
                    "source_id": source_id,
                    "source_snapshot_id": source_snapshot_id,
                    "source_record_hashes": source_record_hashes,
                    "region_code": region_code,
                    "period_id": period_id,
                    "candidate_agent_id": candidate["agent_id"],
                    "candidate_registration_code": candidate.get("registration_code") or None,
                    "candidate_name": candidate.get("name") or None,
                    "candidate_region_code": candidate_region,
                    "candidate_period_id": None,
                    "territory_status": territory_status,
                    "region_match": region_match,
                    "candidate_period_status": "not_established",
                    "source_context_status": "observed",
                    "candidate_status": "candidate_only",
                    "evidence_status": "name_heuristic_only",
                    "candidate_basis": "registry_name_key",
                    "match_method": "registry_normalized_name_candidate",
                    "match_confidence": None,
                    "review_reason": (
                        "multiple_registry_alternatives"
                        if len(alternatives) > 1
                        else "territory_unknown"
                        if region_match is None
                        else "territory_conflict"
                        if not region_match
                        else "name_is_not_identity"
                    ),
                    "seed_claimed_match_method": None,
                    "seed_claimed_match_confidence": None,
                    "amount_weight": weight,
                    "observation_count": observations,
                }
            )

    if not seed_frame.empty:
        for seed in seed_frame.itertuples(index=False):
            normalized_seed = str(seed.normalized_raw_registration_code)
            matching_sources = unresolved_frame.loc[
                unresolved_frame.get(
                    "normalized_raw_registration_code", pd.Series(dtype="string")
                ).astype("string")
                == normalized_seed
            ]
            source_rows = list(matching_sources.itertuples(index=False))
            if not source_rows:
                source_rows = [None]
            for source_row in source_rows:
                raw_code = (
                    _optional_context_text(getattr(source_row, "raw_registration_code", None))
                    if source_row is not None
                    else _optional_context_text(seed.raw_registration_code)
                )
                candidate_rows.append(
                    {
                        "raw_registration_code": raw_code,
                        "normalized_raw_registration_code": normalized_seed,
                        "counterparty_name": (
                            _optional_context_text(getattr(source_row, "counterparty_name", None))
                            if source_row is not None
                            else None
                        ),
                        "counterparty_name_key": (
                            _optional_context_text(
                                getattr(source_row, "counterparty_name_key", None)
                            )
                            if source_row is not None
                            else None
                        ),
                        "source_family": (
                            _optional_context_text(getattr(source_row, "source_family", None))
                            if source_row is not None
                            else None
                        ),
                        "source_id": (
                            _optional_context_text(getattr(source_row, "source_id", None))
                            if source_row is not None
                            else "edr_identity_bridge_seed"
                        ),
                        "source_snapshot_id": (
                            _optional_context_text(getattr(source_row, "source_snapshot_id", None))
                            if source_row is not None
                            else None
                        ),
                        "source_record_hashes": (
                            _source_record_hash_list(
                                getattr(source_row, "source_record_hashes", ())
                            )
                            if source_row is not None
                            else []
                        ),
                        "region_code": (
                            _optional_context_text(getattr(source_row, "region_code", None))
                            if source_row is not None
                            else None
                        ),
                        "period_id": (
                            _optional_context_text(getattr(source_row, "period_id", None))
                            if source_row is not None
                            else None
                        ),
                        "candidate_agent_id": str(seed.agent_id),
                        "candidate_registration_code": None,
                        "candidate_name": None,
                        "candidate_region_code": None,
                        "candidate_period_id": None,
                        "territory_status": "unknown",
                        "region_match": None,
                        "candidate_period_status": "not_established",
                        "source_context_status": (
                            "observed" if source_row is not None else "not_observed"
                        ),
                        "candidate_status": "candidate_only",
                        "evidence_status": "unverified_seed_claim",
                        "candidate_basis": "unverified_seed",
                        "review_reason": "unverified_seed",
                        "match_method": "unverified_seed_claim",
                        "match_confidence": None,
                        "seed_claimed_match_method": seed.match_method,
                        "seed_claimed_match_confidence": seed.match_confidence,
                        "amount_weight": (
                            float(getattr(source_row, "amount_weight", 0.0) or 0.0)
                            if source_row is not None
                            else 0.0
                        ),
                        "observation_count": (
                            int(getattr(source_row, "observation_count", 0) or 0)
                            if source_row is not None
                            else 0
                        ),
                    }
                )

    candidate_columns = [
        "raw_registration_code",
        "normalized_raw_registration_code",
        "counterparty_name",
        "counterparty_name_key",
        "source_family",
        "source_id",
        "source_snapshot_id",
        "source_record_hashes",
        "region_code",
        "period_id",
        "candidate_agent_id",
        "candidate_registration_code",
        "candidate_name",
        "candidate_region_code",
        "candidate_period_id",
        "territory_status",
        "region_match",
        "candidate_period_status",
        "source_context_status",
        "candidate_status",
        "evidence_status",
        "candidate_basis",
        "review_reason",
        "match_method",
        "match_confidence",
        "seed_claimed_match_method",
        "seed_claimed_match_confidence",
        "amount_weight",
        "observation_count",
    ]
    candidate_frame = pd.DataFrame.from_records(candidate_rows, columns=candidate_columns)
    resolved_frame = pd.DataFrame(
        columns=[
            "normalized_raw_registration_code",
            "agent_id",
            "match_method",
            "match_confidence",
            "candidate_registration_code",
            "candidate_name",
            "amount_weight",
            "observation_count",
        ]
    )

    manifest = {
        "schema_version": "1.2",
        "confidence_calibration": "not_established",
        "manual_seed_present": not seed_frame.empty,
        "manual_seed_applied": False,
        "manual_seed_candidate_rows": int(
            candidate_frame.get("candidate_basis", pd.Series(dtype=str)).eq("unverified_seed").sum()
        ),
        "unresolved_identity_rows": len(unresolved_frame),
        "unresolved_unique_numeric_ids": int(
            unresolved_frame["normalized_raw_registration_code"].astype(str).nunique()
            if not unresolved_frame.empty
            else 0
        ),
        "candidate_matches": len(candidate_frame),
        "resolved_matches": 0,
        "resolution_methods": (
            candidate_frame.get("match_method", pd.Series(dtype=str))
            .astype(str)
            .value_counts()
            .to_dict()
            if not candidate_frame.empty
            else {}
        ),
    }
    return unresolved_frame, candidate_frame, resolved_frame, manifest


def _augment_lookup_with_identity_bridge(
    lookup: dict[str, str],
    bridge_resolved: pd.DataFrame,
) -> dict[str, str]:
    """Keep heuristic bridge output from authorizing participant relinking."""
    return dict(lookup)


def _participant_resolution_coverage(
    frame: pd.DataFrame,
    *,
    raw_columns: Sequence[str],
    resolved_columns: Sequence[str],
) -> tuple[float | None, int, int]:
    raw_identities: set[str] = set()
    resolved_identities: set[str] = set()
    for raw_column, resolved_column in zip(raw_columns, resolved_columns, strict=True):
        raw_series = _coerce_string_series(frame, raw_column)
        resolved_series = _coerce_string_series(frame, resolved_column)
        for raw_value, resolved_value in zip(raw_series, resolved_series, strict=False):
            normalized = _normalize_identity_key(raw_value)
            if not normalized:
                continue
            raw_identities.add(normalized)
            if str(resolved_value).strip():
                resolved_identities.add(normalized)
    if not raw_identities:
        return None, 0, 0
    return (
        len(resolved_identities) / float(len(raw_identities)),
        len(resolved_identities),
        len(raw_identities),
    )


def _link_participants(
    frame: pd.DataFrame,
    *,
    lookup: dict[str, str],
    identity_namespace: str,
    source_col: str,
    target_col: str,
    source_out: str,
    target_out: str,
    target_registry: pd.DataFrame | None = None,
    target_region_column: str | None = None,
    target_source_id: str | None = None,
) -> pd.DataFrame:
    """Resolve declared keys, requiring consistent geography for scoped targets."""
    if (target_registry is None) != (target_region_column is None):
        raise ValueError("participant_target_scope_incomplete")
    if target_registry is not None and identity_namespace != "registration_code":
        raise ValueError("participant_registration_scope_required")
    if identity_namespace not in {"agent", "registration_code", "tax_id", "edrpou"}:
        raise ValueError(f"unsupported participant identity namespace: {identity_namespace}")
    linked = frame.copy()
    if source_col in linked.columns:
        linked[source_out] = linked[source_col].map(
            lambda value: _resolve_agent_id(
                value,
                lookup,
                identity_namespace=identity_namespace,
            )
        )
    if target_col in linked.columns:
        direct = frame[target_col].map(
            lambda value: _resolve_agent_id(
                value,
                lookup,
                identity_namespace=identity_namespace,
            )
        )
        # The identifier-only Prozorro feed makes no territorial claim. The
        # named supplier proxy, even with a missing column, is region-scoped.
        identifiers_only = target_source_id == "prozorro_full" and not {
            "supplier_name",
            "supplier_region_code",
        }.intersection(frame.columns)
        if (
            target_registry is not None
            and target_region_column is not None
            and not identifiers_only
        ):
            # The namespace-aware resolver already proves direct keys and their
            # numeric aliases. Region evidence can only disqualify a subject.
            requested = set(direct.dropna())
            regions: dict[str, str | None] = {}
            if {"agent_id", "registration_code", "region_code"} <= set(target_registry):
                for identity, registration, region in target_registry[
                    ["agent_id", "registration_code", "region_code"]
                ].itertuples(index=False, name=None):
                    subject = _optional_context_text(identity)
                    if not subject or subject not in requested:
                        continue
                    if (
                        _resolve_agent_id(
                            registration, lookup, identity_namespace="registration_code"
                        )
                        != subject
                    ):
                        continue
                    observed_region = _known_region(region)
                    if regions.setdefault(subject, observed_region) != observed_region:
                        regions[subject] = None
            observed = (
                frame[target_region_column]
                if target_region_column in frame
                else pd.Series(None, dtype=object, index=frame.index)
            )
            direct = pd.Series(
                [
                    subject
                    if (location := _known_region(region)) is not None
                    and regions.get(subject) == location
                    else None
                    for subject, region in zip(direct, observed, strict=True)
                ],
                index=frame.index,
                dtype=object,
            )
        linked[target_out] = direct
    return linked


def _build_synthetic_multiscale_payload(
    agent_registry_runtime: pd.DataFrame,
    cell_registry: pd.DataFrame,
    cell_state: pd.DataFrame,
) -> dict[str, Any]:
    agents = _ensure_agent_numeric_columns(agent_registry_runtime)
    if agents.empty:
        agents = pd.DataFrame(
            {"agent_id": ["agent::00000000"], "revenue": [0.0], "employees": [0.0]}
        )
        agents["region_numeric"] = 0.0
        agents["assets"] = 0.0
        agents["liabilities"] = 0.0
    incomes = np.maximum(
        _sanitize_numeric_series(agents["revenue"], fill=0.0, lower=0.0, upper=1e12).to_numpy(
            dtype=float
        ),
        1.0,
    )
    employees = _sanitize_numeric_series(
        agents["employees"], fill=0.0, lower=0.0, upper=1e9
    ).to_numpy(dtype=float)
    n_agents = len(agents)
    employers = np.full(n_agents, -1, dtype=int)
    if n_agents > 0:
        employers[:-1] = 0
    wage_offer = np.nan_to_num(
        incomes / np.maximum(employees, 1.0), nan=1.0, posinf=1.0, neginf=1.0
    )
    firms = pd.DataFrame(
        {
            "labor_count": [float(max(1.0, employees.sum()))],
            "wage_offer": [float(np.nanmean(wage_offer))],
        }
    )
    cells = cell_state.copy()
    if cells.empty:
        cells = pd.DataFrame(
            {
                "cell_id": ["cell::0::0"],
                "region_numeric": [0],
                "sector_numeric": [0],
                "population": [1.0],
                "employment": [0.0],
                "output": [0.0],
                "distress_score": [0.0],
                "public_service_index": [0.0],
            }
        )
    cell_population = _sanitize_numeric_series(cells["population"], fill=1.0, lower=0.0, upper=1e9)
    cell_employment = _sanitize_numeric_series(cells["employment"], fill=0.0, lower=0.0, upper=1e9)
    cell_output = _sanitize_numeric_series(cells["output"], fill=0.0, lower=0.0)
    cell_distress = _sanitize_numeric_series(
        cells["distress_score"], fill=0.0, lower=0.0, upper=1.0
    )
    cell_public_service = _sanitize_numeric_series(
        cells["public_service_index"], fill=0.0, lower=0.0, upper=1.0
    )
    household_cells = cells.head(max(1, min(32, len(cells)))).copy()
    household_population = _sanitize_numeric_series(
        household_cells["population"], fill=1.0, lower=0.0, upper=1e9
    )
    household_output = _sanitize_numeric_series(household_cells["output"], fill=0.0, lower=0.0)
    household_distress = _sanitize_numeric_series(
        household_cells["distress_score"], fill=0.0, lower=0.0, upper=1.0
    )
    household_public_service = _sanitize_numeric_series(
        household_cells["public_service_index"], fill=0.0, lower=0.0, upper=1.0
    )
    household_cells["household_count"] = np.maximum(
        np.ceil(household_population / 3.0),
        1.0,
    )
    household_cells["disposable_income"] = np.maximum(
        household_output / np.maximum(household_cells["household_count"], 1.0),
        1.0,
    )
    household_cells["poverty_rate"] = household_distress
    household_cells["transfer_intensity"] = household_public_service
    payload = {
        "agents": {
            "age": [30.0 + (idx % 25) for idx in range(n_agents)],
            "skill_level": np.clip(
                (employees + 1.0) / np.maximum(employees.max() + 1.0, 1.0), 0.1, 2.0
            ).tolist(),
            "income": incomes.tolist(),
            "reported_income": (0.92 * incomes).tolist(),
            "risk_aversion": np.clip(np.linspace(0.2, 0.8, n_agents), 0.0, 1.0).tolist(),
            "is_employed": (employees > 0.0).tolist(),
            "employer_id": employers.tolist(),
        },
        "firms": firms.to_dict(orient="list"),
        "cells": {
            "active": [True] * len(cells),
            "region_code": pd.to_numeric(cells["region_numeric"], errors="coerce")
            .fillna(0)
            .astype(int)
            .tolist(),
            "sector_id": pd.to_numeric(cells["sector_numeric"], errors="coerce")
            .fillna(0)
            .astype(int)
            .tolist(),
            "population": cell_population.tolist(),
            "employment": cell_employment.tolist(),
            "output": cell_output.tolist(),
            "distress_score": cell_distress.tolist(),
            "public_service_index": cell_public_service.tolist(),
        },
        "household_cells": {
            "active": [True] * len(household_cells),
            "cell_id": list(range(len(household_cells))),
            "household_count": household_cells["household_count"].astype(float).tolist(),
            "disposable_income": household_cells["disposable_income"].astype(float).tolist(),
            "poverty_rate": household_cells["poverty_rate"].astype(float).tolist(),
            "transfer_intensity": household_cells["transfer_intensity"].astype(float).tolist(),
        },
    }
    return payload


def _validation_subset(
    runtime_agents: pd.DataFrame,
    cell_registry: pd.DataFrame,
    cell_state: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, list[str]]:
    agent_limit = _int_env("POLISYOS_UKRAINE_DATA_BINDINGS_AGENT_LIMIT", 1024)
    cell_limit = _int_env("POLISYOS_UKRAINE_DATA_BINDINGS_CELL_LIMIT", 256)
    warnings: list[str] = []

    validation_agents = runtime_agents.head(agent_limit).copy()
    if len(validation_agents) < len(runtime_agents):
        warnings.append(
            f"bindings_validation_agent_sampled:{len(validation_agents)}/{len(runtime_agents)}"
        )

    referenced_cell_ids = set(
        _coerce_string_series(validation_agents, "cell_id", fill="")
        .replace("", pd.NA)
        .dropna()
        .tolist()
    )
    validation_cells = cell_registry[
        cell_registry["cell_id"].astype("string").isin(referenced_cell_ids)
    ].copy()
    if validation_cells.empty:
        validation_cells = cell_registry.head(cell_limit).copy()
    elif len(validation_cells) > cell_limit:
        validation_cells = validation_cells.head(cell_limit).copy()
    if len(validation_cells) < len(cell_registry):
        warnings.append(
            f"bindings_validation_cell_sampled:{len(validation_cells)}/{len(cell_registry)}"
        )

    validation_cell_ids = set(_coerce_string_series(validation_cells, "cell_id", fill="").tolist())
    validation_cell_state = cell_state[
        cell_state["cell_id"].astype("string").isin(validation_cell_ids)
    ].copy()
    if validation_cell_state.empty:
        validation_cell_state = cell_state.head(len(validation_cells) or cell_limit).copy()

    return validation_agents, validation_cells, validation_cell_state, warnings


__all__ = ()
