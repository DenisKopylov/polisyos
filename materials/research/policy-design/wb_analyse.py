import gzip, os, json, collections
from pathlib import Path

Q = Path(__file__).resolve().parent


def corpus(key):
    offset = 0
    for f in sorted((Q / "wb").glob(key + "-*.json.gz")):
        data = json.loads(gzip.decompress(f.read_bytes()))
        assert data["offset"] == offset and data["rows"]
        offset += len(data["rows"])
        yield from data["rows"]
    assert offset == int(data["total"])


def table(key):
    return {r["id"]: r for r in corpus(key)}


sets = {}
allrows = []
for key in ["design", "delivery", "review", "later", "evidence", "evaluation"]:
    seq = list(corpus(key))
    rows = table(key)
    allrows.extend(rows.values())
    sets[key] = set(p for r in rows.values() for p in r["project"])
    print(
        key,
        len(seq),
        len(rows),
        len(sets[key]),
        sum(1 for r in rows.values() if r["length"]),
        sum(1 for r in rows.values() if len(r["project"]) > 1),
        sum(not r["project"] for r in rows.values()),
        min(r["date"] for r in rows.values()),
        max(r["date"] for r in rows.values()),
    )
print(
    "shared",
    len(
        set.intersection(
            *(v for k, v in sets.items() if k in ("design", "delivery", "review", "later"))
        )
    ),
)
keys = ["design", "delivery", "review", "later"]
by = collections.defaultdict(lambda: collections.defaultdict(list))
for k in keys:
    for r in table(k).values():
        for p in r["project"]:
            by[p][k].append(r)


def eligible(d, n=3):
    return all(
        len(d[k]) == 1 and len(d[k][0]["project"]) == 1 and d[k][0]["lang"] == "English"
        for k in keys[:n]
    )


def show(p, d):
    a = d["design"][0]
    print(p, a["title"][:72], *[d[k][0]["guid"] for k in keys if d[k]])


print(
    "rows,IDs,guids,digests,summaries,multi-type",
    len(allrows),
    len({r["id"] for r in allrows}),
    len({r["guid"] for r in allrows}),
    len({r["digest"] for r in allrows}),
    sum(bool(r["length"]) for r in allrows),
    sum(";" in r["kind"] for r in allrows),
)
for n in (1, 2, 3, 4):
    linked = [d for d in by.values() if all(d[k] for k in keys[:n])]
    clean = [
        d for d in linked if all(len(d[k]) == 1 and len(d[k][0]["project"]) == 1 for k in keys[:n])
    ]
    english = [d for d in clean if eligible(d, n)]
    print(
        "linked,1-1,English,date inconsistency",
        n,
        len(linked),
        len(clean),
        len(english),
        sum(
            any(d[k][0]["date"] > d[z][0]["date"] for k, z in zip(keys[:n], keys[1:n]))
            for d in english
        ),
    )
print(
    "PPAR and ICRR distinct project IDs", sum(bool(d["later"] and d["review"]) for d in by.values())
)

for name in ("design", "delivery", "review", "later", "evidence", "evaluation"):
    seq = table(name)
    print(
        "cues",
        name,
        collections.Counter(t for r in seq.values() for t in r["features"]).most_common(4),
    )
papers = [r for r in table("evidence").values() if r["lang"] == "English" and r["length"] > 0]
print(
    "English evidence with summary, methods cues x subgroup x spillover",
    len(papers),
    collections.Counter(
        ("counter" in r["features"], "group" in r["features"], "spill" in r["features"])
        for r in papers
    ),
)
pairs = [d for d in by.values() if eligible(d, 2) and all(d[k][0]["length"] for k in keys[:2])]
for cue in ("qualified", "capacity", "rights", "exclusion", "spill", "climate"):
    print(
        cue,
        len(pairs),
        collections.Counter(
            (cue in d["design"][0]["features"], cue in d["delivery"][0]["features"]) for d in pairs
        ),
    )
