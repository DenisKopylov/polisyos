"""Paired design-to-delivery analysis over the saved World Bank catalog slice."""

from __future__ import annotations

import collections
import gzip
import json
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
KINDS = ("design", "delivery", "review", "later", "evidence", "evaluation")
ATTRS = (
    "group", "spill", "error", "counter", "adapts", "capacity", "delivery",
    "exclusion", "qualified", "rights", "horizon", "climate", "experiments",
)
STOP = Path.home() / "Downloads/PolicyOS_Работа_1_2/Подготовка-2/.stop-local"


def guard() -> None:
    if STOP.exists() or shutil.disk_usage(HERE).free < 3 * 1024**3:
        raise SystemExit("STOP: local disk floor or stop marker")


def read(kind: str) -> dict[str, dict]:
    rows: dict[str, dict] = {}
    offset = 0
    page_files = sorted((HERE / "wb").glob(f"{kind}-*.json.gz"))
    for path in page_files:
        guard()
        page = json.loads(gzip.decompress(path.read_bytes()))
        if page["offset"] != offset or not page["rows"]:
            raise ValueError(f"broken page sequence: {path.name}")
        offset += len(page["rows"])
        for row in page["rows"]:
            rows.setdefault(str(row["id"]), row)
    if page_files and offset != int(page["total"]):
        raise ValueError(f"page total mismatch for {kind}: {offset}/{page['total']}")
    return rows


def main() -> None:
    guard()
    sets = {k: read(k) for k in KINDS}
    all_ids = {doc_id for table in sets.values() for doc_id in table}
    by_project: dict[str, dict[str, list[dict]]] = collections.defaultdict(
        lambda: collections.defaultdict(list)
    )
    for kind in KINDS[:4]:
        for row in sets[kind].values():
            for project in set(row.get("project", [])):
                by_project[project][kind].append(row)

    pairs = []
    for project, docs in sorted(by_project.items()):
        if docs["design"] and docs["delivery"]:
            pairs.append((project, docs))

    clean = []
    for project, docs in pairs:
        d, i = docs["design"], docs["delivery"]
        if (len(d) == len(i) == 1 and len(d[0]["project"]) == len(i[0]["project"]) == 1
                and d[0].get("lang") == i[0].get("lang") == "English"
                and d[0].get("length", 0) > 0 and i[0].get("length", 0) > 0):
            clean.append((project, d[0], i[0]))

    def feature(row: dict, name: str) -> bool:
        return name in row.get("features", [])

    cooccur = {}
    for attr in ATTRS:
        cells = collections.Counter((feature(d, attr), feature(i, attr)) for _, d, i in clean)
        cooccur[attr] = {f"{a}:{b}": cells[(a, b)] for a, b in ((False, False), (False, True), (True, False), (True, True))}

    # Topic/prose disagreement is reported per document, never as ground truth.
    compare_by_kind = {}
    missing = {}
    language = {}
    for kind, table in sets.items():
        kinds = collections.Counter()
        miss = lang = 0
        english_with_abstract = 0
        for row in table.values():
            prose = set(row.get("features", []))
            topics = set(row.get("topics", []))
            eligible_abstract = bool(row.get("length", 0))
            is_english = row.get("lang") == "English"
            english_with_abstract += eligible_abstract and is_english
            for attr in ATTRS:
                kinds[(attr, attr in prose, attr in topics, eligible_abstract, is_english)] += 1
            miss += not bool(row.get("length", 0))
            lang += not is_english
        compare_by_kind[kind] = {
            "docs": len(table), "missing_abstract": miss, "non_english": lang,
            "english_with_abstract": english_with_abstract,
            "prose_only_pairs_all_docs": sum(v for (a, p, t, ok, en), v in kinds.items() if p and not t),
            "prose_only_pairs_abstract_present": sum(v for (a, p, t, ok, en), v in kinds.items() if p and not t and ok),
            "prose_only_pairs_english_abstract": sum(v for (a, p, t, ok, en), v in kinds.items() if p and not t and ok and en),
            "topic_only_pairs_all_docs": sum(v for (a, p, t, ok, en), v in kinds.items() if t and not p),
            "both_pairs": sum(v for (a, p, t, ok, en), v in kinds.items() if p and t),
        }

    summary = {
        "source": "saved 132-page wb/ catalog slice; no network refresh",
        "document_denominators": {
            "rows_by_kind": {k: len(v) for k, v in sets.items()},
            "unique_ids_all_kinds": len(all_ids),
            "unique_guids_all_kinds": len({r.get("guid") for table in sets.values() for r in table.values()}),
            "ids_with_any_abstract": sum(bool(r.get("length")) for table in sets.values() for r in table.values()),
        },
        "project_link_denominators": {
            "projects_with_design_and_delivery": len(pairs),
            "strict_one_to_one_english_abstract_pairs": len(clean),
            "projects_with_any_of_design_delivery_review_later": len(by_project),
        },
        "strict_pair_feature_cooccurrence_design_then_delivery": cooccur,
        "abstract_and_topic_diagnostic": compare_by_kind,
        "projects_with_attr_change": {},
    }

    panels = json.loads((HERE / "PANELS.json").read_text())
    panel_projects = set()
    def collect_panel_projects(value: object) -> None:
        if isinstance(value, dict):
            if isinstance(value.get("project"), str):
                panel_projects.add(value["project"])
            for nested in value.values():
                collect_panel_projects(nested)
        elif isinstance(value, list):
            for nested in value:
                collect_panel_projects(nested)

    collect_panel_projects(panels)
    summary["manual_primary_cases"] = {
        project: {"outside_panels": project not in panel_projects,
                  "design_id": next(d["id"] for p, d, i in clean if p == project),
                  "delivery_id": next(i["id"] for p, d, i in clean if p == project)}
        for project in ("P002952", "P151831")
    }

    # Retain candidates for manual primary-source audit; excludes panel IDs downstream.
    for attr in ("rights", "group", "exclusion", "counter", "spill", "qualified", "capacity", "climate"):
        examples = []
        for project, d, i in clean:
            if feature(d, attr) != feature(i, attr):
                examples.append({"project": project, "attribute": attr,
                                 "design": {k: d.get(k) for k in ("id", "guid", "date", "title", "features", "topics")},
                                 "delivery": {k: i.get(k) for k in ("id", "guid", "date", "title", "features", "topics")}})
        summary["projects_with_attr_change"][attr] = examples[:80]

    guard()
    (HERE / "wb_paired.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"denominators": summary["document_denominators"],
                      "project_denominators": summary["project_link_denominators"],
                      "cooccurrence": cooccur, "diagnostics": compare_by_kind}, ensure_ascii=False))


if __name__ == "__main__":
    main()
