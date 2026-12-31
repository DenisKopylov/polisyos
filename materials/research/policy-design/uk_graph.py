"""Recheck GOV.UK sibling selection and enumerate the lexical alternatives locally."""
import collections
import gzip
import itertools
import json
from pathlib import Path
import runpy

frame = Path(__file__).resolve().parent / "uk-catalog"
selector = runpy.run_path(str(frame / "paired.py"))
selector["guard"]()
sample = json.loads((frame / "paired.json").read_bytes())
assert selector["build"]() == sample, "displayed organisation or pair drift"
rows = [json.loads(line) for line in gzip.open(frame / "catalogue.jsonl.gz", "rt")]
selected = sample["selected_examples"]
assert len(rows) == len({row['id'] for row in rows}) == sample["rows_scanned"]


def expand(items):
    """Enumerate within title buckets only, retaining roles and common publishers."""
    buckets = collections.defaultdict(dict)
    for row in items:
        title = row.get("title") or ""
        key = selector["family_key"](title)
        if key:
            for role in selector["roles"](title, row.get("description") or ""):
                buckets[key, role][row["id"]] = selector["org_ids"](row)
    by_pair = {}
    for key in sorted({k for k, _ in buckets}):
        for a, b in selector["PAIR_KINDS"]:
            lhs, rhs = buckets[key, a], buckets[key, b]
            for p, q in itertools.product(lhs, rhs):
                both = lhs[p] & rhs[q]
                if p != q and both:
                    by_pair[p, q, a + "_vs_" + b] = sorted(both)
    return by_pair


complete = expand(rows)
assert complete == expand(reversed(rows))
saved = {(row["left"]["id"], row["right"]["id"], row["kind"]):
         row["matched_organisation"] for row in selected}
assert len(saved) == len(selected) == 24
assert len({row["family_key"] for row in selected}) == 23
assert all(org in complete[p] for p, org in saved.items())
assert len(complete) == 26
undirected = lambda links: {frozenset((x, y)) for x, y, _ in links}
assert len(undirected(complete)) == 25 and len(undirected(saved)) == 24
assert {u for x, y, _ in complete for u in (x, y)} == {u for u, _, _ in saved} | {v for _, v, _ in saved}
assert len({u for x, y, _ in complete for u in (x, y)}) == 47
missing = undirected(complete) - undirected(saved)
assert missing == {frozenset((selector["CURATED_IDS"]["ietf_process"],
                             selector["CURATED_IDS"]["ietf_impact"]))}
assert len([p for p, orgs in complete.items() if len(orgs) > 1]) == 2
print("rows", len(rows), "sample", len(saved), "typed", len(complete),
      "undirected", len(undirected(complete)), "missing", sorted(next(iter(missing))))
selector["guard"]()
