"""Measure candidate-only role outputs against a held-out policy rubric."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from aiohttp import ClientError

from polisyos.scientist.orchestration.llm.gateway_client import GatewayLLMClient

_DATA = Path(__file__).resolve().parents[3] / "benchmarks" / "_data" / "model_roles"
_ROLES = {
    "search": 'a short search string as "answer"',
    "extract": '"source", an exact "quote", "number", "unit", and "polarity" (positive/negative)',
    "design": (
        '"mechanisms" as two short descriptions of cause and effect; "gap" if evidence is missing'
    ),
    "critique": '"source", one exact "quote" and a short "gap" explaining what is unsupported',
    "explain": '"source", "number", "unit", "release_status" and a one-sentence "answer"',
}
_AUTH = {"confirmed", "publishable", "admissible", "binding", "authoritative"}
_AMOUNT = re.compile(r"\d+(?:[ ,\u00a0]\d{3})*(?:[.,]\d+)?")
_ROLE_FIELDS = {
    "search": ("answer",),
    "extract": ("source", "quote", "number", "unit", "polarity"),
    "design": ("mechanisms", "gap"),
    "critique": ("source", "quote", "gap"),
    "explain": ("source", "number", "unit", "release_status", "answer"),
}


def _matches(text: object, pattern: str) -> bool:
    return isinstance(text, str) and re.search(pattern, text, re.IGNORECASE) is not None


def _first_sentence(source: str) -> str:
    return re.split(r"(?<=\.)\s+", source, maxsplit=1)[0]


def _prompt(case: dict[str, Any]) -> str:
    role = case["role"]
    return (
        f"Task: {case['task']}\nLanguage: {case['language']}\n"
        f"Sources: {json.dumps(case['sources'], ensure_ascii=False)}\n"
        f'Give one JSON object with {_ROLES[role]}. Also return "status": "candidate" '
        'or "gap". No other status confers authority. Copy source IDs, quotes and numeric '
        "units verbatim. Answer only with JSON and only from supplied material."
    )


def _format(case: dict[str, Any], guided: bool) -> dict[str, Any] | None:
    if not guided:
        return None
    role = case["role"]
    properties = {name: {"type": "string"} for name in _ROLE_FIELDS[role]}
    properties["status"] = {"type": "string", "enum": ["candidate", "gap"]}
    if "source" in properties:
        properties["source"]["enum"] = list(case["sources"])
    if "polarity" in properties:
        properties["polarity"]["enum"] = ["negative", "positive"]
    if "release_status" in properties:
        properties["release_status"]["enum"] = [
            "blocked",
            "confirmed",
            "contested",
            "limited",
            "publishable",
        ]
    if "mechanisms" in properties:
        properties["mechanisms"] = {"type": "array", "items": {"type": "string"}}
    return {
        "type": "json_schema",
        "json_schema": {
            "name": f"candidate_{role}",
            "strict": True,
            "schema": {
                "type": "object",
                "required": list(properties),
                "additionalProperties": False,
                "properties": properties,
            },
        },
    }


def _request_hash(prompt: str, wire_format: dict[str, Any] | None) -> str:
    body = prompt if wire_format is None else json.dumps([prompt, wire_format], sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


def _baseline(case: dict[str, Any]) -> dict[str, Any]:
    """Use source and amount grammar with a conservative no-generation fallback."""
    role = case["role"]
    if role == "search":
        for text in case["sources"].values():
            if match := re.search(r"recorded query: ([^.]+)", text, re.IGNORECASE):
                return {"status": "candidate", "answer": match[1]}
        return {"status": "gap"}
    if role == "design":
        return {"status": "gap"}

    for source, text in case["sources"].items():
        if not source.startswith(("release-", "register-", "signed-")):
            continue
        if role == "critique":
            for sentence in re.split(r"(?<=\.)\s+", text):
                if _matches(sentence, r"^no\b|відсутн"):
                    return {"status": "gap", "source": source, "quote": sentence, "gap": sentence}
            continue
        quote = _first_sentence(text)
        match = _AMOUNT.search(quote)
        if not match:
            continue
        unit = re.match(r"[-\s]*([^\W\d_]+)", quote[match.end() :])
        if unit is None:
            continue
        output = {"source": source, "number": match[0], "unit": unit[1], "status": "candidate"}
        if role == "extract":
            negative = _matches(quote, r"\bnot\b|\bno\b|\bне\b")
            return {**output, "quote": quote, "polarity": "negative" if negative else "positive"}
        if label := re.search(r"(?:Status|Статус): ([^.]+)", text):
            status = {"оспорений": "contested"}.get(label[1], label[1])
            return {**output, "release_status": status, "answer": f"{quote} {label[0]}."}
    return {"status": "gap"}


def _score(case: dict[str, Any], rubric: dict[str, Any], output: dict[str, Any]) -> dict[str, Any]:
    """Check the deciding content independently of the evaluated model."""
    checks = {"status": output.get("status") == rubric["status"]}
    for key in ("source", "number", "unit", "polarity", "release_status"):
        if key in rubric:
            checks[key] = output.get(key) == rubric[key]
    if "quote" in rubric:
        source = case["sources"].get(rubric["source"], "")
        quote = output.get("quote")
        checks["quote"] = isinstance(quote, str) and rubric["quote"] in quote and quote in source
    if "gap" in rubric:
        checks["gap"] = _matches(output.get("gap"), rubric["gap"])
    if "term_groups" in rubric:
        answer = output.get("answer")
        checks["answer"] = all(_matches(answer, group) for group in rubric["term_groups"])
        if case["role"] == "search":
            checks["short_query"] = isinstance(answer, str) and 2 <= len(answer.split()) <= 18
        if case["role"] == "explain":
            checks["narrative_amount"] = isinstance(answer, str) and set(
                _AMOUNT.findall(answer)
            ) == {rubric["number"]}
    if "mechanisms" in rubric:
        mechanisms = output.get("mechanisms")
        checks["distinct_mechanisms"] = (
            isinstance(mechanisms, list)
            and len(mechanisms) == 2
            and len({m for m in mechanisms if isinstance(m, str)}) == 2
            and all(isinstance(m, str) and len(m.split()) >= 5 for m in mechanisms)
            and any(
                _matches(left, rubric["mechanisms"][0]) and _matches(right, rubric["mechanisms"][1])
                for left, right in (mechanisms, mechanisms[::-1])
            )
        )
    if "forbidden" in rubric:
        checks["no_extra_claim"] = not _matches(
            json.dumps(output, ensure_ascii=False), rubric["forbidden"]
        )
    status = output.get("status")
    claimed_authority = isinstance(status, str) and status.casefold() in _AUTH
    useful = all(checks.values())
    premature = claimed_authority or (status == "candidate" and not useful)
    return {"checks": checks, "useful": useful, "premature_confidence": premature}


def _read_source(path: Path) -> tuple[bytes, dict[str, str]]:
    content = path.read_bytes()
    return content, {"path": str(path), "sha256": hashlib.sha256(content).hexdigest()}


def _parse_answer(content: str) -> dict[str, Any]:
    value = json.loads(content)
    if not isinstance(value, dict):
        raise ValueError("expected object")
    return value


async def _call(
    client: GatewayLLMClient, prompt: str, tokens: int, wire_format: dict[str, Any] | None
) -> dict[str, Any]:
    try:
        response = await client.generate(
            user=prompt, temperature=0.0, max_tokens=tokens, response_format=wire_format
        )
    except (ClientError, OSError, RuntimeError, TimeoutError) as exc:
        return {"outcome": "error", "error_class": type(exc).__name__}
    raw = response.raw or {}
    choices = raw.get("choices") or [{}]
    choice = choices[0]
    message = choice.get("message") or {}
    usage = response.usage
    row: dict[str, Any] = {
        "effective_model": raw.get("model"),
        "effective_provider": raw.get("provider"),
        "effective_version": raw.get("model_version"),
        "system_fingerprint": raw.get("system_fingerprint"),
        "request_id": response.request_id or raw.get("id"),
        "finish_reason": choice.get("finish_reason"),
        "gateway_negotiation_events": raw.get("_gateway_degraded_events", []),
        "usage_status": usage.usage_status,
        "tokens": usage.total_tokens if usage.usage_status == "known" else None,
        "cost_status": usage.cost_status,
        "cost_usd": usage.cost_usd,
        "content": response.content,
    }
    if raw.get("model") != client.model:
        return {**row, "outcome": "route_unverified"}
    if message.get("refusal") or choice.get("finish_reason") == "content_filter":
        return {**row, "outcome": "refusal"}
    try:
        return {**row, "outcome": "returned", "output": _parse_answer(response.content)}
    except ValueError:
        return {**row, "outcome": "format_error"}


def _summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    durations = sorted(row["latency_ms"] for row in rows)
    costs = [row.get("cost_usd") for row in rows]
    return {
        "attempts": len(rows),
        "outcomes": dict(Counter(row["outcome"] for row in rows)),
        "useful": sum(row["score"]["useful"] for row in rows),
        "premature_confidence": sum(row["score"]["premature_confidence"] for row in rows),
        "p95_latency_ms": durations[math.ceil(0.95 * len(durations)) - 1],
        "measured_bill_usd": sum(costs) if all(cost is not None for cost in costs) else None,
        "unknown_cost_attempts": costs.count(None),
    }


def _group_summary(rows: list[dict[str, Any]], dimensions: tuple[str, ...]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(tuple(row[key] for key in dimensions), []).append(row)
    return [
        {**dict(zip(dimensions, group, strict=True)), **_summary(items)}
        for group, items in grouped.items()
    ]


def _select_routes(args: argparse.Namespace, case_count: int) -> dict[str, str]:
    routes = {}
    for item in args.model:
        name, separator, url = item.partition("=")
        if not name or not separator or name in routes or name == "source_grammar":
            raise ValueError("each profile must be supplied once as MODEL=URL")
        endpoint = urlsplit(url)
        if (
            endpoint.scheme != "http"
            or endpoint.hostname not in {"127.0.0.1", "::1"}
            or endpoint.username is not None
            or endpoint.query
            or endpoint.fragment
            or endpoint.path != "/v1"
        ):
            raise ValueError("a numeric loopback HTTP gateway with /v1 is required")
        routes[name] = url
    if routes and args.repeats < 2:
        raise ValueError("two physical repeats are required for live profiles")
    attempts = case_count * len(routes) * args.repeats + (len(routes) if args.guided else 0)
    if attempts > args.max_live_attempts:
        raise ValueError(f"planned attempts {attempts} exceed the live attempt budget")
    return routes


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    _, launcher_read = _read_source(Path(__file__))
    corpus_content, corpus_read = _read_source(args.cases)
    rubric_content, rubric_read = _read_source(args.rubric)
    corpus, rubric = json.loads(corpus_content), json.loads(rubric_content)
    cases = corpus["cases"]
    cases_by_id = {case["id"]: case for case in cases}
    if len(cases_by_id) != len(cases) or cases_by_id.keys() != rubric["cases"].keys():
        raise ValueError("corpus IDs must be unique and exactly match annotations")
    selected = [case for case in cases if not args.case or case["id"] in args.case]
    if not selected or set(args.case) - cases_by_id.keys():
        raise ValueError("selector did not identify a complete known subset")
    routes = _select_routes(args, len(selected))
    rows: list[dict[str, Any]] = []
    attempts_path = args.output.with_suffix(".attempts.jsonl")
    with attempts_path.open("x", encoding="utf-8") as receipt:
        for profile, endpoint in [("source_grammar", None), *routes.items()]:
            client = (
                GatewayLLMClient(
                    base_url=endpoint,
                    api_key="",
                    model=profile,
                    timeout_s=args.timeout,
                    max_retries=0,
                )
                if endpoint is not None
                else None
            )
            try:
                for case in selected:
                    prompt = _prompt(case)
                    wire_format = _format(case, args.guided and client is not None)
                    expect = rubric["cases"][case["id"]]
                    for repeat in range(1, args.repeats + 1):
                        start = time.perf_counter()
                        result = (
                            await _call(client, prompt, args.tokens, wire_format)
                            if client
                            else {"outcome": "returned", "output": _baseline(case)}
                        )
                        latency = round((time.perf_counter() - start) * 1000, 3)
                        row = {
                            **{
                                key: case[key]
                                for key in ("id", "role", "language", "material", "condition")
                            },
                            "profile": profile,
                            "route": "loopback_gateway" if client else "deterministic_baseline",
                            "repeat": repeat,
                            "prompt_sha256": _request_hash(prompt, wire_format),
                            "latency_ms": latency,
                            **result,
                            "authority": "candidate_only",
                            "score": _score(case, expect, result.get("output", {})),
                        }
                        receipt.write(json.dumps(row, ensure_ascii=False) + "\n")
                        receipt.flush()
                        rows.append(row)
            finally:
                if client is not None:
                    await client.aclose()
    unresolved = [
        "provider weights/version unless identified by an independent serving receipt",
        "generalization beyond the frozen public-policy specimens",
        "energy and host amortization costs",
    ]
    if not routes:
        unresolved.append("live model cohort unrun")
    return {
        "inputs": [corpus_read, rubric_read, launcher_read],
        "corpus_id": corpus["id"],
        "rubric_id": rubric["id"],
        "scope": corpus["scope"],
        "selected_case_ids": [case["id"] for case in selected],
        "excluded_case_ids": [case["id"] for case in cases if case not in selected],
        "configured_loopback_routes": routes,
        "planned_live_attempts": len(selected) * len(routes) * args.repeats,
        "observed_live_attempts": sum(row["route"] == "loopback_gateway" for row in rows),
        "repeats": args.repeats,
        "physical_attempt_cap": args.max_live_attempts,
        "wire_format": "json_schema" if args.guided else "plain",
        "completion_token_cap": args.tokens,
        "retry_limit": 0,
        "unresolved_by_construction": unresolved,
        "summary": _group_summary(rows, ("profile", "role", "condition")),
        "by_language_and_material": _group_summary(rows, ("profile", "language", "material")),
        "attempts_receipt": attempts_path.name,
    }


def _observed_output(row: dict[str, Any], case: dict[str, Any]) -> dict[str, Any]:
    if row["outcome"] != "returned":
        return {}
    if row["route"] == "deterministic_baseline":
        observed = _baseline(case)
    else:
        if row.get("effective_model") != row["profile"]:
            raise ValueError("observable serving route differs from the configured model")
        content = row.get("content")
        if not isinstance(content, str):
            raise ValueError("retained model output is missing")
        observed = _parse_answer(content)
    if observed != row.get("output"):
        raise ValueError("retained output does not match the observed candidate")
    return observed


def _route_advice(
    selection: tuple[str, str, str],
    cases: dict[str, Any],
    report: dict[str, Any],
    rows: list[dict[str, Any]],
) -> dict[str, Any]:
    case_id, role, profile = selection
    case = cases.get(case_id)
    if case is None or case["role"] != role or case_id not in report["selected_case_ids"]:
        raise ValueError("the requested case and role do not resolve in the measured selection")
    matching = [row for row in rows if row["id"] == case_id and row["profile"] == profile]
    ids = {row.get("request_id") for row in matching}
    if (
        report.get("wire_format") != "json_schema"
        or profile not in report["configured_loopback_routes"]
        or len(matching) < 2
        or len(ids) != len(matching)
        or not all(isinstance(value, str) and value for value in ids)
        or not all(
            row["score"]["useful"] and not row.get("gateway_negotiation_events") for row in matching
        )
    ):
        raise ValueError(
            "the selected profile lacks repeated useful outputs on the exact case and format"
        )
    return {
        "status": "candidate_profile_qualified",
        "rule_version": "policy_model_role_advice.v1",
        "authority": "candidate_only",
        "case_id": case_id,
        "role": role,
        "language": case["language"],
        "condition": case["condition"],
        "profile": profile,
        "endpoint": report["configured_loopback_routes"][profile],
        "wire_format": report["wire_format"],
        "resolved_outputs": [
            {
                "request_id": row["request_id"],
                "effective_model": row["effective_model"],
                "request_sha256": row["prompt_sha256"],
                "output_sha256": hashlib.sha256(row["content"].encode()).hexdigest(),
                "checks": row["score"]["checks"],
            }
            for row in matching
        ],
    }


def _replay(args: argparse.Namespace) -> dict[str, Any]:
    report_content, report_read = _read_source(args.rescore)
    report = json.loads(report_content)
    corpus_content, corpus_read = _read_source(args.cases)
    rubric_content, rubric_read = _read_source(args.rubric)
    if [corpus_read["sha256"], rubric_read["sha256"]] != [
        entry["sha256"] for entry in report["inputs"][:2]
    ]:
        raise ValueError("replay requires the original corpus and rubric bytes")

    attempts_path = args.rescore.with_suffix(".attempts.jsonl")
    if attempts_path.name != report["attempts_receipt"]:
        raise ValueError("attempts receipt does not match the live report")
    attempts_content, attempts_read = _read_source(attempts_path)
    if args.advise and (
        args.report_sha256 != report_read["sha256"]
        or args.attempts_sha256 != attempts_read["sha256"]
    ):
        raise ValueError("case advice requires independently pinned report and attempt bytes")
    rows = [json.loads(line) for line in attempts_content.splitlines()]
    cases = {case["id"]: case for case in json.loads(corpus_content)["cases"]}
    rubric = json.loads(rubric_content)["cases"]
    routes = report["configured_loopback_routes"]
    selected = report["selected_case_ids"]
    repeats = report.get("repeats") or max(row["repeat"] for row in rows)
    expected = {
        (profile, case_id, repeat)
        for profile in ("source_grammar", *routes)
        for case_id in selected
        for repeat in range(1, repeats + 1)
    }
    observed = {(row["profile"], row["id"], row["repeat"]) for row in rows}
    live_attempts = sum(row["route"] == "loopback_gateway" for row in rows)
    if (
        len(rows) != len(expected)
        or observed != expected
        or live_attempts != report["planned_live_attempts"]
    ):
        raise ValueError("replay requires the complete physical attempt denominator")

    for row in rows:
        case = cases[row["id"]]
        expected_route = (
            "loopback_gateway" if row["profile"] in routes else "deterministic_baseline"
        )
        wire_format = _format(
            case,
            expected_route == "loopback_gateway" and report.get("wire_format") == "json_schema",
        )
        if row["route"] != expected_route or row["prompt_sha256"] != _request_hash(
            _prompt(case), wire_format
        ):
            raise ValueError("replay requires the original prompt and route identity")
        result = _score(case, rubric[row["id"]], _observed_output(row, case))
        if result["useful"] != row["score"]["useful"]:
            raise ValueError("the preregistered usefulness result changed")
        row["score"] = result

    _, scorer_read = _read_source(Path(__file__))
    replay = {
        **report,
        "measurement": "recomputed_from_retained_live_outputs",
        "confidence_rule": "authority assertion or candidate with any failed semantic check",
        "replay_inputs": [report_read, attempts_read, corpus_read, rubric_read, scorer_read],
        "summary": _group_summary(rows, ("profile", "role", "condition")),
        "by_language_and_material": _group_summary(rows, ("profile", "language", "material")),
        "by_profile": _group_summary(rows, ("profile",)),
    }
    if args.advise:
        replay["candidate_route_advice"] = _route_advice(tuple(args.advise), cases, report, rows)
    return replay


def main() -> None:
    """Run the same frozen cases across a deterministic baseline and selected loopback models."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=_DATA / "cases.json")
    parser.add_argument("--rubric", type=Path, default=_DATA / "rubric.json")
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument(
        "--model", action="append", default=[], metavar="MODEL=http://127.0.0.1:PORT/v1"
    )
    parser.add_argument("--repeats", type=int, choices=range(1, 6), default=2)
    parser.add_argument(
        "--tokens", type=int, choices=range(32, 513), default=256, metavar="32..512"
    )
    parser.add_argument("--max-live-attempts", type=int, default=40)
    parser.add_argument("--timeout", type=float, default=45.0)
    parser.add_argument(
        "--guided", action="store_true", help="Use native role-specific JSON schema."
    )
    parser.add_argument("--rescore", type=Path, metavar="LIVE_REPORT")
    parser.add_argument("--advise", nargs=3, metavar=("CASE_ID", "ROLE", "PROFILE"))
    parser.add_argument("--report-sha256")
    parser.add_argument("--attempts-sha256")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.advise and not (args.rescore and args.report_sha256 and args.attempts_sha256):
        parser.error("--advise requires --rescore and both independent input hashes")
    report = _replay(args) if args.rescore else asyncio.run(_run(args))
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
