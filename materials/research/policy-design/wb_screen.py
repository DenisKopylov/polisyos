"""Screen World Bank reports. Persist identifiers and derived features only."""

import datetime as dt, gzip, hashlib, json, os, re, shutil, time, urllib.parse, urllib.request
from pathlib import Path

HOME = Path(__file__).resolve().parent
ROOT = HOME / "wb"
BASE = "https://search.worldbank.org/api/v3/wds?"
TYPES = dict(
    design="Project Appraisal Document",
    delivery="Implementation Completion and Results Report",
    review="Implementation Completion Report Review",
    later="Project Performance Assessment Report",
    evidence="Policy Research Working Paper",
    evaluation="IEG Evaluation",
)
FIELDS = "id,docdt,display_title,projectid,lang,count,abstracts,subtopic,docty,guid"
CUES = dict(
    group=r"heterogene|subgroup|distribut(ion|ive)|inequal|vulnerab",
    spill=r"spillover|externalit|general equilibrium|displacemen|cross.border|peer effect",
    error=r"uncertain|sensitiv|bound(s|ing)\b|misreport|misclassif|bias|measurement error",
    counter=r"counterfactual|difference.in.difference|randomi[sz]|regression discontinuity|instrumental variable|synthetic control",
    adapts=r"adapt(ation|ive)|iterative|monitoring|feedback|learning|adjustment",
    capacity=r"capacit(y|ies)|institutional development|workforce|staffing|bottleneck",
    delivery=r"procurement|implement(ation|ed)|contractor|disbursement|operational",
    exclusion=r"take.up|ineligib|exclu(sion|ded)|informal|barrier|attrition|dropout|non.compliance",
    qualified=r"limitation|unintended|delay|fail|shortfall|uneven|underperform|insufficient|unsatisfactory|offset by|did not|not achieved",
    rights=r"consent|consultation|indigenous|accountabil|grievance|human rights|resettlement",
    horizon=r"long.term|long.run|intergenerational|sustainab|resilien|dynamic",
    climate=r"climate|flood|drought|decarbon|coastal|disaster",
    experiments=r"quasi.experiment|natural experiment|regression discontinuity|randomi[sz]ed|field experiment",
)
REGEX = {k: re.compile(v, re.I) for k, v in CUES.items()}


def guard():
    if (Path(os.environ["D"]) / ".stop-local").exists() or shutil.disk_usage(
        HOME
    ).free < 3 * 1024**3:
        raise SystemExit(94)


def row(it):
    title = " ".join(it.get("display_title", "").split())
    summary = it.get("abstracts") or {}
    summary = summary.get("cdata!", "") if isinstance(summary, dict) else str(summary)
    topics = it.get("subtopic", "")
    tokens = title.lower() + " " + summary.lower()
    return dict(
        id=it["id"],
        guid=it.get("guid"),
        date=it.get("docdt", "")[:10],
        project=sorted(set(re.findall(r"\bP\d{6}\b", it.get("projectid", "")))),
        country=it.get("count", ""),
        lang=it.get("lang", ""),
        kind=it.get("docty", ""),
        title=title[:185],
        length=len(summary),
        digest=hashlib.sha256(tokens.encode()).hexdigest(),
        features=[k for k, pat in REGEX.items() if pat.search(tokens)],
        topics=[k for k, pat in REGEX.items() if pat.search(topics)],
    )


def fetch(url):
    for attempt in range(3):
        guard()
        time.sleep(1.1 + attempt * 6)
        try:
            with urllib.request.urlopen(url, timeout=42) as response:
                body = response.read(12 * 1024**2)
                return json.loads(body), hashlib.sha256(body).hexdigest()
        except Exception as exc:
            print(type(exc).__name__, str(exc)[:100], flush=True)
            if getattr(exc, "code", None) in (429, 401, 403) or attempt == 2:
                raise


def collect(key, kind):
    offset = 0
    while offset < 15000:
        guard()
        f = ROOT / f"{key}-{offset:05d}.json.gz"
        if f.is_file() and not f.is_symlink():
            out = json.loads(gzip.decompress(f.read_bytes()))
        else:
            url = BASE + urllib.parse.urlencode(
                dict(
                    format="json",
                    rows=300,
                    os=offset,
                    docty_exact=kind,
                    fl=FIELDS,
                    srt="docdt",
                    order="asc",
                )
            )
            data, digest = fetch(url)
            assert int(data["os"]) == offset
            entries = [row(v) for k, v in data["documents"].items() if k != "facets"]
            if not entries:
                raise ValueError("empty_page")
            assert all(kind in (part.strip() for part in v["kind"].split(";")) for v in entries)
            out = dict(
                url=url,
                digest=digest,
                utc=dt.datetime.now(dt.timezone.utc).isoformat(),
                offset=offset,
                total=data["total"],
                rows=entries,
            )
            guard()
            with f.open("xb") as fd:
                fd.write(
                    gzip.compress(
                        json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode()
                    )
                )
        if offset == 0 or offset // 300 % 10 == 0:
            print(key, offset, len(out["rows"]), out["total"], flush=True)
        offset += len(out["rows"])
        if offset >= int(out["total"]):
            break
    print(key, offset, "done", flush=True)


if __name__ == "__main__":
    guard()
    ROOT.mkdir(exist_ok=True)
    assert ROOT.resolve() == ROOT
    for key, kind in TYPES.items():
        try:
            collect(key, kind)
        except (ValueError, AssertionError, KeyError) as exc:
            print(key, "invalid response", type(exc).__name__, str(exc)[:100], flush=True)
