#!/usr/bin/env python3
"""Single-pass cue screen of the retained Câmara ementa metadata."""
from __future__ import annotations

import collections
import gzip
import json
import os
import re
import shutil
from pathlib import Path

ROOT = Path.cwd().resolve()
OUT = ROOT / "materials/research/policy-design/br-catalog"
STOP = Path(os.path.expanduser("~/Downloads/PolicyOS_Работа_1_2/Подготовка-2/.stop-local"))
DATA = OUT / "ano-2024-pages.jsonl.gz"


def guard() -> None:
    if STOP.exists() or shutil.disk_usage(ROOT).free < 3 * 1024**3:
        raise SystemExit("STOP: marker present or free space below 3 GiB")


PATTERNS = {
    "enact_or_create": r"\b(?:institui|instituem|cria|criam|estabelece|estabelecem)\b",
    "coordinate_or_implement": r"\b(?:coordena|coordenar|implementa|implementar|regulamenta|regulamentar|executa|executar)\b",
    "amend_or_add": r"\b(?:altera|alteram|altera[cç][aã]o|d[aá] nova reda[cç][aã]o|acrescenta|inclui)\b",
    "repeal_or_revoke": r"\b(?:revoga|revogam|revoga[cç][aã]o|revogar|extingue|extinguir)\b",
    "condition_or_eligibility": r"\b(?:condi[cç][aã]o|condi[cç][oõ]es|requisito|requisitos|crit[eé]rio|cr[ií]t[eé]rios|benefici[aá]rio|eleg[ií]vel|acesso|prazo|vedad[oa])\b",
    "existing_law_reference": r"\b(?:lei|decreto|medida provis[oó]ria|estatuto|c[oó]digo)\s*(?:n[ºo.]?\s*)?\d",
    "coordination_targets": r"\b(?:entes federativos|estados|munic[ií]pios|uni[aã]o|[oó]rg[aã]os|minist[eé]rios|comit[eê]|conselho|sistema nacional)\b",
}
REGEX = {k: re.compile(v, re.I) for k, v in PATTERNS.items()}
POLICY_TYPES = {"PL", "PLP", "PEC", "MPV", "PDL", "PRC", "PLN", "PLV"}


def main() -> None:
    guard()
    counts: collections.Counter[str] = collections.Counter()
    by_type: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    missing: collections.Counter[str] = collections.Counter()
    examples: dict[str, list[int]] = collections.defaultdict(list)
    n = 0
    with gzip.open(DATA, "rt", encoding="utf-8") as source:
        for line in source:
            page = json.loads(line)
            for row in page["rows"]:
                n += 1
                if n % 500 == 0:
                    guard()
                kind = row.get("siglaTipo") or "<missing>"
                text = " ".join((row.get("ementa") or "").casefold().split())
                if not text:
                    missing["empty_ementa"] += 1
                    continue
                hits = [name for name, pattern in REGEX.items() if pattern.search(text)]
                if not row.get("dataApresentacao"):
                    missing["missing_presentation_date_with_ementa"] += 1
                if not kind or kind == "<missing>":
                    missing["missing_type_with_ementa"] += 1
                for hit in hits:
                    counts[hit] += 1
                    by_type[kind][hit] += 1
                    if kind in POLICY_TYPES and len(examples[hit]) < 18:
                        examples[hit].append(int(row["id"]))
                # Co-occurrence is the research target; examples are IDs only.
                for left, right in (("amend_or_add", "condition_or_eligibility"),
                                    ("repeal_or_revoke", "existing_law_reference"),
                                    ("enact_or_create", "coordination_targets"),
                                    ("coordinate_or_implement", "condition_or_eligibility")):
                    if left in hits and right in hits:
                        key = f"cooccur:{left}+{right}"
                        counts[key] += 1
                        by_type[kind][key] += 1
                        if kind in POLICY_TYPES and len(examples[key]) < 18:
                            examples[key].append(int(row["id"]))
    guard()
    result = {
        "candidate_status": "heuristic_screen_not_legal_classification",
        "source": "ano-2024-pages.jsonl.gz; exactly the 282 retained pages, 28,145 records",
        "record_count": n,
        "field_screened": "ementa only; casefolded whitespace normalization",
        "missingness": dict(sorted(missing.items())),
        "cue_counts_nonexclusive": dict(sorted(counts.items())),
        "cue_counts_by_type": {k: dict(sorted(v.items())) for k, v in sorted(by_type.items())},
        "candidate_ids_by_cue_and_policy_type": dict(sorted(examples.items())),
        "limitations": [
            "Cues are lexical flags, not mutually exclusive categories or legal effects.",
            "The retained short synopsis does not contain full text, status, relation edges, or implementation evidence.",
            "Empty ementa is missing text, not evidence of no policy action.",
        ],
    }
    guard()
    temp = OUT / ".paired.json.tmp"
    temp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, OUT / "paired.json")
    print(json.dumps({"records": n, "counts": result["cue_counts_nonexclusive"],
                      "missingness": result["missingness"],
                      "ids": result["candidate_ids_by_cue_and_policy_type"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
