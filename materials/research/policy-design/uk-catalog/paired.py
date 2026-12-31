"""Link sibling GOV.UK research records without comparing every pair."""
from __future__ import annotations

import gzip
import json
import os
import re
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
STOP = Path.home() / "Downloads/PolicyOS_Работа_1_2/Подготовка-2/.stop-local"
SOURCE = HERE / "catalogue.jsonl.gz"
TARGET = HERE / "paired.json"

# Strip only document-role language. Keep year, phase, wave, tier, pilot and
# programme words: they can distinguish different populations/interventions.
ROLE_WORDS = re.compile(
    r"\b(?:provisional|interim|final|initial|early findings|process|impact|"
    r"evaluation|assessment|report|study|findings)\b",
    re.IGNORECASE,
)
ROLE_PATTERNS = {
    "provisional": re.compile(r"\b(?:provisional|interim|initial|early findings)\b", re.I),
    "final": re.compile(r"\bfinal\b", re.I),
    "process": re.compile(r"\bprocess evaluation\b", re.I),
    "impact": re.compile(r"\bimpact evaluation\b", re.I),
}
PAIR_KINDS = (("provisional", "final"), ("process", "impact"))
CURATED_IDS = {
    "isc_interim": "/government/publications/process-evaluation-of-intensive-supervision-courts-pilot-interim-report",
    "isc_final": "/government/publications/process-evaluation-of-the-intensive-supervision-courts-pilot-final-report",
    "ietf_process": "/government/publications/evaluation-of-the-industrial-energy-transformation-fund-ietf",
    "ietf_impact": "/government/publications/industrial-energy-transformation-fund-ietf-interim-impact-evaluation",
    "beas_process": "/government/publications/business-energy-advice-service-beas-pilot-process-evaluation",
    "beas_impact": "/government/publications/business-energy-advice-service-beas-pilot-impact-evaluation",
    "shdf_wave_21_process": "/government/publications/social-housing-decarbonisation-fund-wave-21-process-evaluation-report",
    "shdf_wave_1_impact": "/government/publications/social-housing-decarbonisation-fund-wave-1-impact-evaluation",
}


def guard() -> None:
    stat = os.statvfs(HERE)
    free = stat.f_bavail * stat.f_frsize
    if free < 3 * 1024**3 or STOP.exists():
        raise SystemExit(f"stop condition: free_bytes={free}, marker={STOP.exists()}")


def family_key(title: str) -> str:
    stripped = ROLE_WORDS.sub(" ", title.casefold())
    # Ignore articles, which often differ between GOV.UK title variants.
    return " ".join(word for word in re.findall(r"[a-z0-9]+", stripped) if word not in {"a", "an", "the"})


def roles(title: str, description: str) -> set[str]:
    # Titles determine the artifact's role. Description cues are retained as
    # a fallback only when the title itself has no role marker.
    found = {name for name, pattern in ROLE_PATTERNS.items() if pattern.search(title)}
    if not found:
        found = {name for name, pattern in ROLE_PATTERNS.items() if pattern.search(description)}
    return found


def org_ids(row: dict) -> set[str]:
    return {org[0] for org in row.get("organisations", []) if org and org[0]}


def compact(row: dict, role_set: set[str]) -> dict:
    return {
        "id": row.get("id"),
        "title": row.get("title"),
        "date": row.get("date"),
        "roles": sorted(role_set),
        "organisations": [org[0] for org in row.get("organisations", []) if org and org[0]],
    }


def build() -> dict:
    guard()
    rows = [json.loads(line) for line in gzip.open(SOURCE, "rt", encoding="utf-8")]
    groups: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    by_id: dict[str, dict] = {}
    role_counts = {name: 0 for name in ROLE_PATTERNS}
    eligible = 0
    for row in rows:
        title = row.get("title") or ""
        description = row.get("description") or ""
        row_roles = roles(title, description)
        by_id[row.get("id", "")] = row
        if not row_roles:
            continue
        key = family_key(title)
        if not key:
            continue
        eligible += 1
        for role in row_roles:
            role_counts[role] += 1
            groups[key][role].append(row)

    candidates = []
    for key, role_map in groups.items():
        for left_role, right_role in PAIR_KINDS:
            left_rows = role_map.get(left_role, [])
            right_rows = role_map.get(right_role, [])
            # An organisation-to-first-record map makes this linear in the
            # family size; it never enumerates all document combinations.
            left_by_org = {}
            right_by_org = {}
            for row in left_rows:
                for org in org_ids(row):
                    left_by_org.setdefault(org, row)
            for row in right_rows:
                for org in org_ids(row):
                    right_by_org.setdefault(org, row)
            for org in sorted(left_by_org.keys() & right_by_org.keys()):
                left, right = left_by_org[org], right_by_org[org]
                if left.get("id") == right.get("id"):
                    continue
                candidates.append({
                    "kind": f"{left_role}_vs_{right_role}",
                    "family_key": key,
                    "matched_organisation": org,
                    "left": compact(left, {left_role}),
                    "right": compact(right, {right_role}),
                })
                break

    curated = {}
    for name, doc_id in CURATED_IDS.items():
        row = by_id.get(doc_id)
        if row:
            curated[name] = compact(row, roles(row.get("title", ""), row.get("description", "")))
    near_miss = {
        "kind": "shared programme phrase, different intervention wave",
        "records": [curated.get("shdf_wave_21_process"), curated.get("shdf_wave_1_impact")],
        "family_keys": [
            family_key(curated["shdf_wave_21_process"]["title"]),
            family_key(curated["shdf_wave_1_impact"]["title"]),
        ] if "shdf_wave_21_process" in curated and "shdf_wave_1_impact" in curated else [],
        "decision": "not joined: the exact key preserves Wave 2.1 versus Wave 1",
    }
    guard()
    return {
        "status": "candidate_research_only",
        "source": "catalogue.jsonl.gz",
        "rows_scanned": len(rows),
        "role_counts_nonexclusive": role_counts,
        "rows_with_any_role_and_key": eligible,
        "exact_family_candidate_count": len(candidates),
        "selected_examples": candidates,
        "curated_records": curated,
        "near_miss": near_miss,
        "method": {
            "complexity": "O(n + t + c), where t is total title/organisation tokens and c is bounded candidate output",
            "join": "exact normalized title key after removing document-role words; shared publisher required",
            "safeguards": ["phase/wave/tier/year tokens remain in key", "same record never paired with itself", "one candidate pair per family and role pairing", "all matches remain candidates pending page-level verification"],
            "limits": ["catalogue metadata cannot establish report methods or independence", "role phrases can be absent or ambiguous", "different report titles may use nonidentical programme wording", "shared publisher and normalized title do not prove same intervention or cohort"],
        },
    }


def main() -> None:
    result = build()
    guard()
    temp = TARGET.with_suffix(".json.tmp")
    temp.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temp, TARGET)
    print(json.dumps({k: result[k] for k in ("rows_scanned", "role_counts_nonexclusive", "exact_family_candidate_count")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
