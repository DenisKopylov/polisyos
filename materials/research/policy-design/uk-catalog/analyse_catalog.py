"""Derive bounded descriptive checks from the captured public catalogue metadata."""
from __future__ import annotations

import collections
import gzip
import json
import os
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
STOP = Path.home() / "Downloads/PolicyOS_Работа_1_2/Подготовка-2/.stop-local"
PATTERNS = {
    "evaluation": r"\bevaluat\w*\b",
    "impact_assessment_evaluation_study": r"impact (?:assessment|evaluation|study)",
    "forecast_outlook_projection": r"\bforecast\w*\b|\boutlook\b|\bprojection\w*\b",
    "statistics_survey_dataset": r"\bstatistic\w*\b|\bstatistical\b|\bdataset\b|\bsurvey\b",
    "consultation_or_response": r"\bconsultation\b|\bresponses to\b",
    "regulatory_assessment_or_appraisal": r"impact assessment|impact appraisal|appraisal",
    "process_evaluation": r"process evaluation|implementation evaluation|delivery evaluation",
    "interim_or_early_findings": r"\binterim\b|\bearly findings\b",
}


def guard() -> None:
    free = os.statvfs(HERE).f_bavail * os.statvfs(HERE).f_frsize
    if free < 3 * 1024**3 or STOP.exists():
        raise SystemExit(f"stop condition: free={free}, marker={STOP.exists()}")


def main() -> None:
    guard()
    capture = json.loads((HERE / "capture.json").read_text())
    rows = [json.loads(line) for line in gzip.open(HERE / "catalogue.jsonl.gz", "rt", encoding="utf-8")]
    ids = [r.get("id") for r in rows]
    dates = [r.get("date", "") for r in rows if r.get("date")]
    years = collections.Counter(d[:4] for d in dates)
    orgs = collections.Counter(o[1] for r in rows for o in r.get("organisations", []) if len(o) > 1)
    corpus = [(r.get("title") or "") + " " + (r.get("description") or "") for r in rows]
    terms = {name: sum(bool(re.search(pattern, text, re.I)) for text in corpus) for name, pattern in PATTERNS.items()}
    org_landing_pages = [r for r in rows if r.get("id", "").startswith("/government/organisations/")]
    summary = {
        "capture": capture,
        "integrity": {
            "rows": len(rows),
            "distinct_ids": len(set(ids)),
            "duplicate_rows": len(ids) - len(set(ids)),
            "formats_other_than_research": sum(r.get("format") != "research" for r in rows),
            "content_types_other_than_research": sum(r.get("content_type") != "research" for r in rows),
            "display_type_missing": sum(not r.get("display_type") for r in rows),
            "research_at_organisation_pages": sum(r.get("title", "").startswith("Research at ") for r in org_landing_pages),
            "year_min": min(years) if years else None,
            "year_max": max(years) if years else None,
            "dated_before_2000": sum(n for year, n in years.items() if year < "2000"),
            "dated_before_2010": sum(n for year, n in years.items() if year < "2010"),
            "publication_year_1969": years.get("1969", 0),
            "distinct_organisation_names": len(orgs),
            "top_organisations_by_record_links": orgs.most_common(12),
        },
        "title_description_keyword_hits_nonexclusive": terms,
        "keyword_method": "Literal case-insensitive regular-expression matches over title plus description. Categories overlap and do not establish research method, source quality, or causal validity.",
    }
    guard()
    target = HERE / "summary.json"
    temp = HERE / "summary.json.tmp"
    temp.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    os.replace(temp, target)
    print(json.dumps(summary["integrity"], ensure_ascii=False))
    print(json.dumps(summary["title_description_keyword_hits_nonexclusive"], ensure_ascii=False))


if __name__ == "__main__":
    main()
