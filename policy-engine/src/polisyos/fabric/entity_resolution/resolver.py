"""Probabilistic entity resolution across heterogeneous statistical sources."""

from __future__ import annotations

import json
import unicodedata
from itertools import combinations

from .models import EntityMatchCandidate, EntityMatchEvidence, EntityRecord

_METHOD_V2 = "probabilistic_name_identifier_v2"
_STOPWORDS = {"the", "of", "and", "for", "in", "on"}


def _normalize_tokens(value: str) -> set[str]:
    """Return NFC and case-folded Unicode letter/number tokens."""
    normalized = unicodedata.normalize("NFC", value.casefold())
    tokens: set[str] = set()
    current: list[str] = []

    def retain_current() -> None:
        if current:
            token = "".join(current)
            if token not in _STOPWORDS:
                tokens.add(token)
            current.clear()

    for character in normalized:
        category = unicodedata.category(character)
        if category[0] in {"L", "N"} or (category[0] == "M" and current):
            current.append(character)
        else:
            retain_current()
    retain_current()
    return tokens


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _is_known(value: str | None) -> bool:
    return value is not None and bool(value.strip())


def _same_source_id_in_distinct_namespaces(
    left: EntityRecord,
    right: EntityRecord,
) -> bool:
    return (
        left.source == right.source
        and left.entity_id == right.entity_id
        and _is_known(left.namespace)
        and _is_known(right.namespace)
        and left.namespace != right.namespace
    )


def _intervals_overlap_inclusively(
    left: EntityRecord,
    right: EntityRecord,
) -> bool:
    if (
        left.valid_until is not None
        and right.valid_from is not None
        and left.valid_until < right.valid_from
    ):
        return False
    return not (
        right.valid_until is not None
        and left.valid_from is not None
        and right.valid_until < left.valid_from
    )


def _scope_evidence(
    left: EntityRecord,
    right: EntityRecord,
) -> list[EntityMatchEvidence]:
    evidence = [
        EntityMatchEvidence(
            evidence_type="scope_binding",
            detail=(
                f"left_scope_id={left.scope_id};right_scope_id={right.scope_id};"
                "hash_version=v2;candidate_only=true"
            ),
        )
    ]

    namespace_state = (
        "unknown"
        if not (_is_known(left.namespace) and _is_known(right.namespace))
        else "same"
        if left.namespace == right.namespace
        else "different"
    )
    territory_state = (
        "unknown"
        if not (_is_known(left.territory) and _is_known(right.territory))
        else "same"
        if left.territory == right.territory
        else "different"
    )
    if any(
        endpoint is None
        for endpoint in (
            left.valid_from,
            left.valid_until,
            right.valid_from,
            right.valid_until,
        )
    ):
        validity_state = "partly_unknown"
    else:
        validity_state = (
            "overlap_inclusive" if _intervals_overlap_inclusively(left, right) else "disjoint"
        )
    locale_state = (
        "unknown"
        if not (_is_known(left.name_locale) and _is_known(right.name_locale))
        else "same"
        if left.name_locale == right.name_locale
        else "different"
    )

    scope_values = (
        ("namespace", namespace_state, left.namespace, right.namespace),
        ("territory", territory_state, left.territory, right.territory),
        (
            "validity",
            validity_state,
            [
                left.valid_from.isoformat() if left.valid_from is not None else None,
                left.valid_until.isoformat() if left.valid_until is not None else None,
            ],
            [
                right.valid_from.isoformat() if right.valid_from is not None else None,
                right.valid_until.isoformat() if right.valid_until is not None else None,
            ],
        ),
        ("name_locale", locale_state, left.name_locale, right.name_locale),
    )
    for dimension, state, left_value, right_value in scope_values:
        evidence_type = "scope_context" if state in {"same", "overlap_inclusive"} else "scope_limit"
        evidence.append(
            EntityMatchEvidence(
                evidence_type=evidence_type,
                detail=(
                    f"dimension={dimension};state={state};"
                    f"left={json.dumps(left_value, ensure_ascii=True, separators=(',', ':'))};"
                    f"right={json.dumps(right_value, ensure_ascii=True, separators=(',', ':'))};"
                    "context_only=true;never_accepts_or_merges=true"
                ),
            )
        )

    evidence.append(
        EntityMatchEvidence(
            evidence_type="name_comparison_limit",
            detail=(
                "NFC Unicode token similarity is candidate evidence only; "
                "locale labels do not establish translation equivalence"
            ),
        )
    )
    return evidence


class WeightedEntityMatchResolver:
    """Explainable pairwise resolver that emits candidates, never accepted links."""

    def __init__(
        self,
        *,
        method: str = _METHOD_V2,
        max_pairs: int = 100_000,
        max_candidates: int = 10_000,
    ) -> None:
        self._method = method
        self._max_pairs = max(1, max_pairs)
        self._max_candidates = max(1, max_candidates)

    @property
    def method(self) -> str:
        return self._method

    def resolve(
        self,
        records: list[EntityRecord],
        *,
        min_confidence: float = 0.55,
        max_pairs: int | None = None,
        max_candidates: int | None = None,
    ) -> list[EntityMatchCandidate]:
        """Recompute scoped candidate facts from the supplied source records."""
        scope_ids = [record.scope_id for record in records]
        if len(scope_ids) != len(set(scope_ids)):
            raise ValueError("entity resolution records contain duplicate scopes")

        matches: list[EntityMatchCandidate] = []
        pair_limit = self._max_pairs if max_pairs is None else max(1, max_pairs)
        candidate_limit = self._max_candidates if max_candidates is None else max(1, max_candidates)
        pairs_seen = 0
        for left, right in combinations(records, 2):
            if pairs_seen >= pair_limit:
                break
            pairs_seen += 1
            same_source_namespace_exception = _same_source_id_in_distinct_namespaces(
                left,
                right,
            )
            if left.source == right.source and not same_source_namespace_exception:
                continue
            candidate = self._compare_pair(left, right)
            if candidate.confidence < min_confidence:
                continue
            self._retain_candidate(matches, candidate, candidate_limit)
        matches.sort(key=lambda item: (-item.confidence, item.match_id))
        return matches

    @staticmethod
    def _retain_candidate(
        matches: list[EntityMatchCandidate],
        candidate: EntityMatchCandidate,
        limit: int,
    ) -> None:
        if len(matches) < limit:
            matches.append(candidate)
            return
        worst_index, worst = max(
            enumerate(matches),
            key=lambda item: (-item[1].confidence, item[1].match_id),
        )
        if (-candidate.confidence, candidate.match_id) < (-worst.confidence, worst.match_id):
            matches[worst_index] = candidate

    def _compare_pair(self, left: EntityRecord, right: EntityRecord) -> EntityMatchCandidate:
        left_names = {left.canonical_name, *left.aliases}
        right_names = {right.canonical_name, *right.aliases}
        left_name_tokens = set().union(*(_normalize_tokens(value) for value in left_names if value))
        right_name_tokens = set().union(
            *(_normalize_tokens(value) for value in right_names if value)
        )
        name_score = _jaccard(left_name_tokens, right_name_tokens)

        identifier_pairs = {
            (key.casefold(), value.strip().casefold())
            for key, value in left.identifiers.items()
            if value.strip()
        }
        right_identifier_pairs = {
            (key.casefold(), value.strip().casefold())
            for key, value in right.identifiers.items()
            if value.strip()
        }
        shared_identifiers = sorted(identifier_pairs & right_identifier_pairs)
        identifier_score = 1.0 if shared_identifiers else 0.0

        left_attributes = {
            (key.casefold(), value.strip().casefold())
            for key, value in left.attributes.items()
            if value.strip()
        }
        right_attributes = {
            (key.casefold(), value.strip().casefold())
            for key, value in right.attributes.items()
            if value.strip()
        }
        shared_attributes = sorted(left_attributes & right_attributes)
        attribute_score = min(1.0, len(shared_attributes) / 3.0) if shared_attributes else 0.0

        confidence = min(1.0, name_score * 0.55 + identifier_score * 0.35 + attribute_score * 0.10)
        evidence: list[EntityMatchEvidence] = [
            EntityMatchEvidence(
                evidence_type="name_similarity",
                detail="shared_tokens="
                + ",".join(sorted(left_name_tokens & right_name_tokens)[:8]),
                score=name_score,
            )
        ]
        if shared_identifiers:
            evidence.append(
                EntityMatchEvidence(
                    evidence_type="identifier_overlap",
                    detail="shared_identifiers="
                    + ",".join(f"{key}:{value}" for key, value in shared_identifiers),
                    score=identifier_score,
                )
            )
        if shared_attributes:
            evidence.append(
                EntityMatchEvidence(
                    evidence_type="attribute_overlap",
                    detail="shared_attributes="
                    + ",".join(f"{key}:{value}" for key, value in shared_attributes),
                    score=attribute_score,
                )
            )
        evidence.extend(_scope_evidence(left, right))

        return EntityMatchCandidate(
            match_id=EntityMatchCandidate.build_scoped_match_id(
                left.scope_id,
                right.scope_id,
                method=self._method,
            ),
            left_entity_id=left.entity_id,
            right_entity_id=right.entity_id,
            left_source=left.source,
            right_source=right.source,
            confidence=confidence,
            method=self._method,
            evidence=evidence,
            left_record=left.model_copy(deep=True),
            right_record=right.model_copy(deep=True),
        )


__all__ = ["WeightedEntityMatchResolver"]
