"""Recount indexed annotations from the local derived UHRI frame, never contacts a service."""
from collections import Counter, defaultdict
from pathlib import Path
import csv, hashlib, gzip, json, os, shutil

HERE = Path(__file__).resolve().parent
FRAME = HERE / "uhri"


def guard():
    if shutil.disk_usage(HERE).free < 3*1024**3 or (Path.home()/"Downloads/PolicyOS_Работа_1_2/Подготовка-2/.stop-local").exists():
        raise SystemExit("disk stop")


def profile():
    guard()
    meta = json.loads((FRAME/"frame.json").read_bytes())
    data = FRAME/"rows.tsv.gz"
    assert hashlib.sha256(data.read_bytes()).hexdigest() == meta["derived_sha256"]
    counts, positions, cues, uk = Counter(), Counter(), Counter(), Counter()
    by_cycle = defaultdict(Counter)
    keys, docs, rowids, actors, receiving = set(), set(), set(), set(), set()
    by_text = defaultdict(set)
    by_text_state = defaultdict(set)
    by_key = defaultdict(Counter)
    uk_refs = defaultdict(Counter)
    with gzip.open(data,"rt",encoding="utf8") as stream:
        for row in csv.DictReader(stream,delimiter="\t",quoting=csv.QUOTE_NONE):
            counts["rows"] += 1
            if counts["rows"] % 2000 == 0:
                guard()
            assert len(row) == len(meta["fields"]) and None not in row and None not in row.values()
            if row["body"] != "- UPR" or row["type"] != "- Recommendations":
                counts["other"] += 1
                continue
            counts["recommendations"] += 1
            rowids.add(row["id"])
            docs.add(row["doc"])
            state, cycle, issuer = row["state"], row["cycle"], row["issuer"]
            position, key = row["position"], row["key"]
            receiving.add(state)
            actors.update(x for x in issuer.split("|") if x)
            positions[position] += 1
            by_cycle[cycle][position] += 1
            if state.startswith("United Kingdom") and cycle == "- Cycle 4":
                uk[position] += 1
                uk_refs[row["symbol"]][position] += 1
            if not key:
                counts["empty"] += 1
            else:
                keys.add(key)
                if position:
                    by_text[key].add(position)
                    by_text_state[(key,state,cycle)].add(position)
            if "|" in issuer:
                counts["multi_issuer"] += 1
            if not issuer:
                counts["no_issuer"] += 1
            if not position:
                counts["no_position"] += 1
            if position == "Supported/Noted":
                counts["mixed_position_code"] += 1
            if "|" in position:
                counts["multiple_codes"] += 1
            if int(row["themes"]) > 1:
                counts["several_themes"] += 1
            if int(row["groups"]) > 1:
                counts["several_groups"] += 1
            if row["indexed"][:10] == "1900-01-01":
                counts["index_date_not_usable"] += 1
            elif row["indexed"] and row["pub"]:
                if row["indexed"][:10] != row["pub"][:10]:
                    counts["distinct_dates_usable"] += 1
                if row["indexed"][:10] < row["pub"][:10]:
                    counts["indexed_earlier"] += 1
            else:
                counts["one_date_missing"] += 1
            tags = {t for t in row["cues"].split(",") if t}
            assert tags <= set(meta["cues"])
            cues.update(tags)
            for name,keys_needed in {"local_delivery":{"local","delivery"}, "local_resource":{"local","resource"},
                                     "resource_time":{"resource","time"}, "resource_time_review":{"resource","time","review"},
                                     "delivery_review":{"delivery","review"}, "remedy_participation":{"remedy","participation"},
                                     "delivery_norm":{"delivery","norm"}}.items():
                if tags >= keys_needed:
                    by_key[name][position] += 1
    assert counts["rows"] == meta["counts"]["upr_union"]
    assert len(rowids)==counts["recommendations"] and "" not in rowids
    counts.update(unique_texts=len(keys),unique_document_ids=len(docs),distinct_issuer_labels=len(actors),
                  distinct_recipient_labels=len(receiving),
                  recipient_names=len({x for state in receiving for x in state.split("|") if x}),different_positions_for_text=sum(len(x)>1 for x in by_text.values()),
                  different_positions_text_state_cycle=sum(len(x)>1 for x in by_text_state.values()))
    return dict(counts=counts,positions=positions,by_cycle=by_cycle,cues=cues,combinations=by_key,uk=uk,uk_refs=uk_refs)


if __name__ == "__main__":
    print(json.dumps(profile(),ensure_ascii=False,indent=2,sort_keys=True))
