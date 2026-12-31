"""Compare three frozen discovery routes, without treating lexical cues as truth."""
import collections
import hashlib
import json
import sys
from pathlib import Path

here = Path(__file__).resolve().parent
sys.path.insert(0, str(here))
from wb_screen import REGEX
from wb_paired import KINDS, read, guard

def main():
    guard()
    counts = collections.Counter()
    candidates = collections.defaultdict(list)
    seen = set()
    for kind in KINDS:
        for uid, row in read(kind).items():
            if uid in seen:
                raise ValueError("non-disjoint document list")
            seen.add(uid)
            for key in ("qualified", "counter", "exclusion", "rights"):
                # The saved title is a display prefix. A suffix hit need not
                # originate in the abstract. Preserve the ambiguity here.
                prefix = bool(REGEX[key].search(row["title"]))
                text = key in row["features"]
                topic = key in row["topics"]
                sig = (int(prefix), int(text), int(topic))
                counts[(key, sig)] += 1
                if prefix and not text:
                    continue
                if key in ("qualified", "exclusion") and row["lang"] == "English" and row["length"] and kind in ("evidence","delivery"):
                    rank = hashlib.sha256(("retrieval-v1/"+uid).encode()).hexdigest()
                    if topic and not text:
                        group = "topic only"
                    elif text and not prefix:
                        group = "beyond title preview"
                    elif not text and not topic:
                        group = "no cue"
                    else:
                        group = "title preview"
                    candidates[(key,kind,group)].append((rank,uid,row["guid"],row["title"]))
            if len(seen)%500 == 0:
                guard()
    print("documents",len(seen))
    for (key,sig), n in sorted(counts.items()):
        print(key, *sig,n)
    print("first by frozen ID order in each cell")
    for cell, cases in sorted(candidates.items()):
        print(*cell,len(cases),*min(cases)[1:])

if __name__ == "__main__":
    main()
