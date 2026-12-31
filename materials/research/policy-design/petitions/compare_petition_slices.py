#!/usr/bin/env python3
"""Compare official UK Parliament petition CSV slices without retaining text."""

from __future__ import annotations

import csv
import hashlib
import http.client
import io
import json
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlparse


ROOT = Path(__file__).resolve().parents[4]
OUT = ROOT / "materials/research/policy-design/petitions"
STOP = Path.home() / "Downloads/PolicyOS_Работа_1_2/Подготовка-2/.stop-local"
STATES = ("all", "published", "rejected", "with_response", "debated", "not_debated")
BASE_URL = "https://petition.parliament.uk/archived/petitions.csv"
TIMEOUT_SECONDS = 160
MAX_ATTEMPTS = 2
TRANSIENT_HTTP_STATUSES = {408, 425, 429, 500, 502, 503, 504}


def stop_check() -> None:
    if STOP.exists():
        raise SystemExit("STOP: local stop file present")
    free = shutil.disk_usage(ROOT).free
    if free < 3 * 1024**3:
        raise SystemExit("STOP: free space below 3 GiB")


def number(value: str) -> int:
    return int(value.strip().replace(",", "")) if value.strip() else 0


def band_counts(counts: dict[int, int]) -> dict[str, int]:
    return {
        "under_10000": sum(value < 10_000 for value in counts.values()),
        "10000_to_99999": sum(10_000 <= value < 100_000 for value in counts.values()),
        "100000_plus": sum(value >= 100_000 for value in counts.values()),
    }


def fetch_slice(
    state: str, previous_sha256: str | None
) -> tuple[dict[str, object], dict[int, tuple[str, int]]]:
    stop_check()
    url = f"{BASE_URL}?parliament=4&state={state}"
    status = None
    raw = None
    attempts = 0
    failure: dict[str, object] = {}
    while attempts < MAX_ATTEMPTS:
        stop_check()
        attempts += 1
        request = urllib.request.Request(
            url, headers={"User-Agent": "PolicyOS research audit"}
        )
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                status = response.status
                raw = response.read()
            break
        except urllib.error.HTTPError as exc:
            failure = {"http_status": exc.code, "failure_class": "HTTPError"}
            exc.close()
            if exc.code not in TRANSIENT_HTTP_STATUSES or attempts >= MAX_ATTEMPTS:
                break
        except (urllib.error.URLError, TimeoutError, OSError, http.client.IncompleteRead) as exc:
            failure = {"failure_class": type(exc).__name__}
            if attempts >= MAX_ATTEMPTS:
                break
        if attempts < MAX_ATTEMPTS:
            time.sleep(2)
    if raw is None:
        failure.update(
            {
                "available": False,
                "attempts": attempts,
                "timeout_seconds": TIMEOUT_SECONDS,
                "previous_sha256": previous_sha256,
                "sha256_matches_previous": None,
            }
        )
        return failure, {}

    digest = hashlib.sha256(raw).hexdigest()
    reader = csv.reader(io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8-sig", newline=""))
    try:
        headers = next(reader)
    except StopIteration:
        return {
            "http_status": status,
            "available": False,
            "failure_class": "empty_csv",
            "attempts": attempts,
            "previous_sha256": previous_sha256,
            "sha256_matches_previous": None,
        }, {}
    normalized = [header.strip().casefold() for header in headers]
    try:
        url_i = normalized.index("url")
        state_i = normalized.index("state")
        count_i = normalized.index("signatures count")
    except ValueError:
        return {
            "http_status": status,
            "available": False,
            "failure_class": "required_columns_missing",
            "header_count": len(headers),
            "sha256": digest,
            "bytes": len(raw),
            "attempts": attempts,
            "previous_sha256": previous_sha256,
            "sha256_matches_previous": None,
        }, {}

    records: dict[int, tuple[str, int]] = {}
    duplicate_ids: set[int] = set()
    state_counts: Counter[str] = Counter()
    rows = 0
    for row in reader:
        if not row or len(row) <= max(url_i, state_i, count_i):
            continue
        rows += 1
        path_parts = [part for part in urlparse(row[url_i].strip()).path.split("/") if part]
        if not path_parts or not re.fullmatch(r"\d+", path_parts[-1]):
            raise SystemExit(f"STOP: nonnumeric petition ID in {state} CSV")
        petition_id = int(path_parts[-1])
        row_state = row[state_i].strip().casefold()
        signatures = number(row[count_i])
        state_counts[row_state] += 1
        if petition_id in records:
            duplicate_ids.add(petition_id)
        records[petition_id] = (row_state, signatures)

    result = {
        "http_status": status,
        "available": True,
        "attempts": attempts,
        "timeout_seconds": TIMEOUT_SECONDS,
        "bytes": len(raw),
        "sha256": digest,
        "previous_sha256": previous_sha256,
        "sha256_matches_previous": (
            digest == previous_sha256 if previous_sha256 is not None else None
        ),
        "rows": rows,
        "unique_ids": len(records),
        "duplicate_id_count": len(duplicate_ids),
        "row_state_counts": dict(sorted(state_counts.items())),
        "signature_bands": band_counts({key: value[1] for key, value in records.items()}),
    }
    del raw
    return result, records


def intersection(left: set[int], right: set[int]) -> dict[str, int]:
    return {
        "intersection": len(left & right),
        "left_only": len(left - right),
        "right_only": len(right - left),
    }


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    output = OUT / "results.json"
    previous = json.loads(output.read_text(encoding="utf-8")) if output.exists() else {}
    previous_slices = previous.get("slices", {})
    slice_stats: dict[str, dict[str, object]] = {}
    records_by_slice: dict[str, dict[int, tuple[str, int]]] = {}
    for state in STATES:
        old_hash = previous_slices.get(state, {}).get("sha256")
        stats, records = fetch_slice(state, old_hash)
        slice_stats[state] = stats
        if stats.get("available"):
            records_by_slice[state] = records

    sets = {state: set(rows) for state, rows in records_by_slice.items()}
    pairs: dict[str, dict[str, int]] = {}
    names = list(records_by_slice)
    for index, left_name in enumerate(names):
        for right_name in names[index + 1 :]:
            pairs[f"{left_name}__{right_name}"] = intersection(
                sets[left_name], sets[right_name]
            )

    relations: dict[str, int] = {}
    if "all" in sets:
        for state in names:
            if state != "all":
                relations[f"{state}_outside_all"] = len(sets[state] - sets["all"])
    if "published" in sets:
        for state in ("with_response", "debated", "not_debated"):
            if state in sets:
                relations[f"{state}_outside_published"] = len(
                    sets[state] - sets["published"]
                )
    if "published" in sets and "rejected" in sets:
        relations["published_rejected_overlap"] = len(sets["published"] & sets["rejected"])
        relations["published_or_rejected_not_in_all"] = len(
            (sets["published"] | sets["rejected"]) - sets.get("all", set())
        )
        if "all" in sets:
            relations["all_not_published_or_rejected"] = len(
                sets["all"] - sets["published"] - sets["rejected"]
            )

    global_count_values: dict[int, set[int]] = defaultdict(set)
    for rows in records_by_slice.values():
        for petition_id, (_, count) in rows.items():
            global_count_values[petition_id].add(count)
    conflicting_counts = {
        petition_id: values
        for petition_id, values in global_count_values.items()
        if len(values) > 1
    }

    examples: dict[str, list[dict[str, int]]] = {}
    candidate_rules = (
        ("response_below_10000", "with_response", lambda count: count < 10_000),
        ("debated_below_100000", "debated", lambda count: count < 100_000),
        ("not_debated_at_least_100000", "not_debated", lambda count: count >= 100_000),
        ("rejected_at_least_10000", "rejected", lambda count: count >= 10_000),
    )
    for label, state, predicate in candidate_rules:
        rows = records_by_slice.get(state, {})
        candidates = [
            {"id": petition_id, "signatures": record[1]}
            for petition_id, record in rows.items()
            if predicate(record[1])
        ]
        examples[label] = sorted(candidates, key=lambda item: item["id"])[:12]

    result = {
        "measurement": {
            "parliament_parameter": 4,
            "requested_slices": list(STATES),
            "successful_slices": len(records_by_slice),
            "unique_url_count": len(STATES),
            "attempt_count_total": sum(
                int(stats.get("attempts", 1)) for stats in slice_stats.values()
            ),
            "timeout_seconds_per_attempt": TIMEOUT_SECONDS,
            "max_attempts_per_url": MAX_ATTEMPTS,
            "comparison_baseline": "previous results.json slice sha256 values",
            "unit": "unique petition ID per official CSV row",
            "selected_columns": ["URL-derived numeric ID", "State", "Signatures Count"],
            "discarded_columns": ["Petition", "full URL after ID extraction"],
            "personal_fields_requested": False,
        },
        "slices": slice_stats,
        "pairwise_membership": pairs,
        "set_relations": relations,
        "cross_slice_signature_count_conflicts": {
            "count": len(conflicting_counts),
            "example_ids": sorted(conflicting_counts)[:12],
        },
        "exception_candidates": examples,
    }
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    compact = {
        state: {
            "available": stats.get("available"),
            "rows": stats.get("rows"),
            "unique_ids": stats.get("unique_ids"),
            "sha256": stats.get("sha256"),
        }
        for state, stats in slice_stats.items()
    }
    print(json.dumps({"slices": compact, "relations": relations, "exceptions": examples}, sort_keys=True))
    return 0 if len(records_by_slice) == len(STATES) else 2


if __name__ == "__main__":
    raise SystemExit(main())
