"""Bounded metadata-only GOV.UK research-format catalogue screen."""
from __future__ import annotations

import gzip
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
STOP = Path.home() / "Downloads/PolicyOS_Работа_1_2/Подготовка-2/.stop-local"
BASE = "https://www.gov.uk/api/search.json"
COUNT = 1500
FIELDS = "title,link,description,public_timestamp,format,organisations,display_type,content_store_document_type"


def guard() -> None:
    free = os.statvfs(HERE).f_bavail * os.statvfs(HERE).f_frsize
    if free < 3 * 1024**3 or STOP.exists():
        raise SystemExit(f"stop condition: free={free}, marker={STOP.exists()}")


def fetch(start: int) -> dict:
    guard()
    params = {
        "filter_content_store_document_type": "research",
        "count": str(COUNT),
        "start": str(start),
        "order": "public_timestamp",
        "fields": FIELDS,
    }
    url = BASE + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "PolicyOS-public-research/1.0 (bounded catalogue metadata screen)",
        },
    )
    with urllib.request.urlopen(req, timeout=40) as response:
        return json.load(response)


def compact(item: dict) -> dict:
    orgs = item.get("organisations") or []
    return {
        "id": item.get("link") or item.get("_id"),
        "title": item.get("title"),
        "description": item.get("description"),
        "date": item.get("public_timestamp"),
        "format": item.get("format"),
        "content_type": item.get("content_store_document_type"),
        "display_type": item.get("display_type"),
        "organisations": sorted(
            {
                (str(o.get("slug", "")), str(o.get("title", "")))
                for o in orgs
                if isinstance(o, dict)
            }
        ),
    }


def main() -> None:
    started = datetime.now(timezone.utc).isoformat()
    first = fetch(0)
    reported_total = int(first["total"])
    seen: set[str] = set()
    records: list[dict] = []
    offsets: list[dict] = []
    pages = 0
    start = 0
    current = first
    while True:
        guard()
        batch = current.get("results", [])
        actual_start = int(current.get("start", start))
        offsets.append({"requested_start": start, "returned_start": actual_start, "rows": len(batch)})
        if actual_start != start:
            raise RuntimeError(f"unexpected offset: asked {start}, got {actual_start}")
        if not batch:
            break
        pages += 1
        for row in batch:
            item = compact(row)
            if item["id"]:
                records.append(item)
                seen.add(item["id"])
        print(f"page={pages} start={start} rows={len(batch)} captured={len(records)}/{reported_total}", flush=True)
        start += len(batch)
        if start >= reported_total:
            break
        time.sleep(1.2)
        current = fetch(start)
    ended = datetime.now(timezone.utc).isoformat()
    manifest = {
        "source": BASE,
        "query": {
            "filter_content_store_document_type": "research",
            "order": "public_timestamp ascending",
            "count_per_page": COUNT,
            "fields": FIELDS.split(","),
        },
        "started_utc": started,
        "ended_utc": ended,
        "reported_total_first_page": reported_total,
        "records_captured": len(records),
        "distinct_links": len(seen),
        "duplicate_rows": len(records) - len(seen),
        "offsets": offsets,
        "caveat": "Search API exposes offset pagination without a snapshot token. Catalogue edits during traversal could shift rows; compare the stable distinct-link count and preserve the query timestamp.",
    }
    raw = HERE / "catalogue.jsonl.gz"
    tmp = HERE / "catalogue.jsonl.gz.tmp"
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=9) as f:
        for row in records:
            f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    os.replace(tmp, raw)
    (HERE / "capture.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps({**manifest, "bytes_gzip": raw.stat().st_size}, ensure_ascii=False))


if __name__ == "__main__":
    main()
