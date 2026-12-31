#!/usr/bin/env python3
"""Read-only conditional development view over the pinned PolicyOS 1.2 plan."""

import argparse
import hashlib
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PLAN = ROOT.parent / "PolicyOS_Исполнение_1_2" / "План.json"
PLAN_SHA = "df87b592f27955e68d696c45ec099e2a8bdd500fab57567c2d959e836b50a4fe"
PLAN_FIELDS = {"version": "1.2", "revision": "5d7d88a8381247942646205e5785d048814f26e6",
               "auditRevision": "e8a0de994de9e4846f515b0244653ef6f1c54080"}
LOCAL = ("11", "Модели", *(str(n) for n in range(12, 27)), "Сценарии")
BLOCKS = (*LOCAL, "Стенд-2")
OUTCOMES = {"pass", "fail", "partial", "not_established", "not_run"}
RUN_ID = "s1-withheld-id-9897358b04-final"
RUN_NAME = "policyos-stand1-hel1-withheld-id-final"
ZERO_FIELDS = ("resources", "servers", "load_balancers", "primary_ips", "floating_ips",
               "volumes", "networks", "firewalls", "buckets", "storage_boxes",
               "dns_zones", "snapshots", "backups")
ARTIFACTS = ("lease.json", "release.json", "summary.json", "triage.json", "Разбор Стенда-1.md")


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def validate_plan_bytes(raw):
    actual = hashlib.sha256(raw).hexdigest()
    if actual != PLAN_SHA:
        raise ValueError(f"source plan changed: expected {PLAN_SHA}, got {actual}")
    plan = json.loads(raw)
    for key, expected in PLAN_FIELDS.items():
        if plan.get(key) != expected:
            raise ValueError(f"source plan field {key} changed")
    return plan


def load_plan():
    raw = PLAN.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    plan = validate_plan_bytes(raw)
    by_block = {block["id"]: block for block in plan["blocks"]}
    missing = [block for block in BLOCKS if block not in by_block or not by_block[block].get("tasks")]
    if missing:
        raise ValueError("source plan is missing blocks/tasks: " + ", ".join(missing))
    return plan, sha, by_block


def task_index(by_block):
    result = {}
    for block_id in BLOCKS:
        block = by_block[block_id]
        for task in block["tasks"]:
            if task["id"] in result:
                raise ValueError(f"duplicate source task ID: {task['id']}")
            result[task["id"]] = (block, task)
    return result


def local_needs(task):
    """Apply the explicit scheduling instruction in task 21.10 to the local view."""
    result = list(task.get("needs", []))
    if task["id"] in ("21.12", "21.14"):
        result.remove("21.10")
    elif task["id"] == "21.10":
        result.append("26.14")
    elif task["id"] == "Сценарии.12":
        result.append("21.10")
    return result


def needs(block, task):
    result = local_needs(task)
    if block["tasks"][0] is task and block.get("predecessor") and block["id"] != "11":
        if block["predecessor"] not in result:
            result.append(block["predecessor"])
    return result


def stand1_gate(teardown=None, report=None):
    run_dir = ROOT / "Стенд-1-финал"
    teardown = teardown or run_dir / "teardown.json"
    report = report or run_dir / "Разбор Стенда-1.md"
    checks, errors = [], []
    try:
        data = json.loads(teardown.read_text(encoding="utf-8"))
    except Exception as exc:
        return False, checks, [f"cannot read teardown: {exc}"]
    if not isinstance(data, dict):
        return False, checks, ["teardown root must be a JSON object"]
    for key, expected in (("run_id", RUN_ID), ("name", RUN_NAME)):
        if data.get(key) == expected:
            checks.append(f"{key} bound")
        else:
            errors.append(f"{key} must be {expected!r}")
    if data.get("status") != "deleted":
        errors.append("status must be 'deleted'")
    after = data.get("after", {})
    for key in ZERO_FIELDS:
        value = after.get(key) if isinstance(after, dict) else None
        if not isinstance(value, int) or isinstance(value, bool) or value != 0:
            errors.append(f"after.{key} must be numeric zero")
    if not any(item.startswith("after.") for item in errors):
        checks.append("all resource counters are zero")
    hashes = data.get("sha256", {})
    if not isinstance(hashes, dict):
        hashes = {}
    for name in ARTIFACTS:
        path = report if name == "Разбор Стенда-1.md" else teardown.parent / name
        expected = hashes.get(name)
        try:
            actual = digest(path)
        except OSError:
            errors.append(f"missing/unreadable artifact: {name}")
            continue
        if not isinstance(expected, str) or len(expected) != 64:
            errors.append(f"sha256[{name!r}] missing or malformed")
        elif actual != expected.lower():
            errors.append(f"SHA-256 mismatch: {name}")
        else:
            checks.append(f"SHA-256 verified: {name}")
    if report.is_file():
        checks.append("report exists; red outcomes are allowed for local repair")
    else:
        errors.append("final report is missing")
    return not errors, checks, errors


def parse_pairs(values, label):
    result = {}
    for value in values:
        if "=" not in value:
            raise ValueError(f"{label} must use TASK=VALUE")
        key, val = value.split("=", 1)
        if not key or not val or key in result:
            raise ValueError(f"invalid/duplicate {label} entry: {value}")
        result[key] = val
    return result


def evidence_inputs(proofs, outcomes, tasks):
    paths, results = parse_pairs(proofs, "--evidence"), parse_pairs(outcomes, "--outcome")
    if set(paths) != set(results):
        raise ValueError("each --evidence TASK=PATH needs exactly one --outcome TASK=RESULT")
    evidence = {}
    for task_id, raw_path in paths.items():
        if task_id not in tasks or task_id.startswith("Стенд-2."):
            raise ValueError(f"task is outside local development scope: {task_id}")
        outcome = results[task_id]
        if outcome not in OUTCOMES:
            raise ValueError(f"bad outcome for {task_id}: choose {', '.join(sorted(OUTCOMES))}")
        path = Path(raw_path).expanduser().resolve(strict=True)
        if not path.is_file() or not 1 <= path.stat().st_size <= 16 * 1024 * 1024:
            raise ValueError(f"evidence for {task_id} must be a regular file, 1 byte–16 MiB")
        evidence[task_id] = {"outcome": outcome, "path": path, "sha": digest(path)}
    return evidence


def choose_blocks(value):
    if not value or value == "all":
        return BLOCKS
    if value not in BLOCKS:
        raise ValueError(f"unknown block {value}; choose from {', '.join(BLOCKS)}")
    return (value,)


def show_graph(by_block, chosen):
    for block_id in chosen:
        block = by_block[block_id]
        print(f"[{block_id}] {block['title']} ({len(block['tasks'])} source tasks)")
        if block_id == "11":
            print("  entry: final Stand-1 report + teardown gate; not Stand-1.12 acceptance")
        elif block.get("predecessor"):
            print(f"  predecessor: {block['predecessor']}")
        for task in block["tasks"]:
            deps = ",".join(needs(block, task)) or "—"
            gate = "; gate=Stand-1-final" if block_id == "11" else ""
            print(f"  {task['id']} [{task.get('mode', 'local')}] needs={deps}{gate} | {task['title']}")
        if block_id == "Стенд-2":
            print("  CLOUD_LOCKED: separate permission required; this layer has no unlock flag")


def ready(plan, by_block, chosen, gate_ok, evidence):
    states = []
    for block_id in chosen:
        block = by_block[block_id]
        for task in block["tasks"]:
            task_id = task["id"]
            if block_id == "Стенд-2":
                states.append((task_id, "CLOUD_LOCKED", "separate permission required"))
            elif task_id in evidence:
                item = evidence[task_id]
                states.append((task_id, "EVIDENCE_PRESENT_NOT_ACCEPTANCE", item["outcome"] + "; sha256=" + item["sha"]))
            elif not gate_ok:
                states.append((task_id, "BLOCKED_GATE", "final report/teardown incomplete"))
            else:
                required = needs(block, task)
                missing = [dep for dep in required if dep not in evidence]
                if missing:
                    states.append((task_id, "WAITING_EVIDENCE", "missing " + ", ".join(missing)))
                    continue
                limited = [dep for dep in required if evidence[dep]["outcome"] != "pass"]
                if block_id == "11":
                    limited.append("Стенд-1.12 acceptance withheld")
                state = "ELIGIBLE_LOCAL_WITH_LIMITS" if limited else "ELIGIBLE_LOCAL"
                states.append((task_id, state, "; ".join(limited) or "development only; acceptance is separate"))
    return states


def self_test(plan, by_block):
    def check(label, ok):
        if not ok:
            raise ValueError("self-test failed: " + label)
        print("PASS " + label)

    try:
        validate_plan_bytes(b"{}")
    except ValueError as exc:
        check("plan hash mismatch is detected", "source plan changed" in str(exc))
    else:
        check("plan hash mismatch is detected", False)

    with tempfile.TemporaryDirectory(prefix="policyos-transition-") as tmp:
        root = Path(tmp)
        report = root / "Разбор Стенда-1.md"
        report.write_text("12 отказов, неполный прогон; локальная работа продолжается.\n", encoding="utf-8")
        for name in ARTIFACTS:
            if name != report.name:
                (root / name).write_text("synthetic " + name, encoding="utf-8")
        data = {"run_id": RUN_ID, "name": RUN_NAME, "status": "deleted",
                "after": {field: 0 for field in ZERO_FIELDS},
                "sha256": {name: digest(report if name == report.name else root / name) for name in ARTIFACTS}}
        td = root / "teardown.json"

        def gate():
            td.write_text(json.dumps(data), encoding="utf-8")
            return stand1_gate(td, report)[0]

        check("red report plus deletion and zero inventory opens local gate", gate())
        data["run_id"] = "wrong"
        check("wrong run ID blocks", not gate())
        data["run_id"] = RUN_ID
        data["name"] = "wrong"
        check("wrong name blocks", not gate())
        data["name"] = RUN_NAME
        data["after"]["primary_ips"] = 1
        check("remaining resource blocks", not gate())
        data["after"]["primary_ips"] = 0
        data["sha256"]["summary.json"] = "0" * 64
        check("bad artifact hash blocks", not gate())
        data["sha256"]["summary.json"] = digest(root / "summary.json")
        del data["sha256"]["triage.json"]
        check("missing artifact hash blocks", not gate())
        data["sha256"]["triage.json"] = digest(root / "triage.json")
        report.unlink()
        check("missing report blocks", not gate())

        proof = root / "11.01-proof.md"
        proof.write_text("Observed failure; no acceptance.\n", encoding="utf-8")
        evidence = {"11.01": {"outcome": "fail", "path": proof, "sha": digest(proof)}}
        states = dict((task, state) for task, state, _ in ready(plan, by_block, ("11",), True, evidence))
        check("failed evidence stays conditional", states.get("11.04") == "ELIGIBLE_LOCAL_WITH_LIMITS")
        from graphlib import TopologicalSorter

        tasks = task_index(by_block)
        graph = {key: needs(*pair) for key, pair in tasks.items()}
        check("local order covers the pinned graph without cycles",
              set(TopologicalSorter(graph).static_order()) == set(tasks))
        check("the source schedule stays pinned",
              all("21.10" in tasks[key][1]["needs"] for key in ("21.12", "21.14")))
        check("only the intended local dependencies move",
              all("21.10" not in graph[key] for key in ("21.12", "21.14"))
              and "26.14" in graph["21.10"] and "21.10" in graph["Сценарии.12"])
        for key, prerequisite in (("21.10", "26.14"), ("Сценарии.12", "21.10")):
            proofs = {dep: {"outcome": "pass", "sha": digest(proof)}
                      for dep in graph[key] if dep != prerequisite}
            def state_for_task():
                return next(state for item, state, _ in
                            ready(plan, by_block, (tasks[key][0]["id"],), True, proofs)
                            if item == key)
            check(f"{key} waits for {prerequisite}", state_for_task() == "WAITING_EVIDENCE")
            proofs[prerequisite] = {"outcome": "partial", "sha": digest(proof)}
            check(f"{key} keeps incomplete evidence limited",
                  state_for_task() == "ELIGIBLE_LOCAL_WITH_LIMITS")
        cloud = ready(plan, by_block, ("Стенд-2",), True, {})
        check("Stand-2 cannot be unlocked here", all(state == "CLOUD_LOCKED" for _, state, _ in cloud))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("source")
    gate = sub.add_parser("gate")
    gate.add_argument("--teardown", type=Path)
    gate.add_argument("--report", type=Path)
    graph = sub.add_parser("graph")
    graph.add_argument("--block")
    show = sub.add_parser("show")
    show.add_argument("task_id")
    check = sub.add_parser("ready")
    check.add_argument("--block")
    check.add_argument("--teardown", type=Path)
    check.add_argument("--report", type=Path)
    check.add_argument("--evidence", action="append", default=[], metavar="TASK=PATH")
    check.add_argument("--outcome", action="append", default=[], metavar="TASK=RESULT")
    sub.add_parser("self-test")
    args = parser.parse_args()
    try:
        if args.cmd == "self-test":
            plan, _, blocks = load_plan()
            self_test(plan, blocks)
            print("PASS all overlay self-tests")
            return 0
        plan, sha, blocks = load_plan()
        if args.cmd == "source":
            print(f"source={PLAN}\nsha256={sha}\nrevision={PLAN_FIELDS['revision']}\nread-only")
            return 0
        if args.cmd == "gate":
            ok, checks, errors = stand1_gate(args.teardown, args.report)
            for item in checks:
                print("OK    " + item)
            for item in errors:
                print("BLOCK " + item)
            print("LOCAL GATE OPEN; Stand-1.12 is not formally accepted." if ok else "LOCAL GATE CLOSED.")
            return 0 if ok else 2
        tasks = task_index(blocks)
        if args.cmd == "graph":
            show_graph(blocks, choose_blocks(args.block))
            return 0
        if args.cmd == "show":
            if args.task_id not in tasks:
                raise ValueError("unknown source task ID: " + args.task_id)
            block, task = tasks[args.task_id]
            print(f"{task['id']} | {task['title']}\nblock={block['id']} needs={','.join(needs(block, task)) or '—'}")
            for field in ("mode", "where", "accept", "proof", "evidence", "break"):
                if task.get(field) is not None:
                    print(f"\n[{field}]\n{task[field]}")
            print("\nOverlay output is not formal acceptance.")
            return 0
        if args.cmd == "ready":
            chosen = choose_blocks(args.block)
            gate_ok, checks, errors = stand1_gate(args.teardown, args.report)
            evidence = evidence_inputs(args.evidence, args.outcome, tasks)
            if "11" in chosen:
                for item in checks:
                    print("OK    " + item)
                for item in errors:
                    print("BLOCK " + item)
            states = ready(plan, blocks, chosen, gate_ok, evidence)
            for task, state, detail in states:
                print(f"{state:31} {task}  {detail}")
            print("All states are development evidence/eligibility only; none means accepted.")
            return 0 if gate_ok or all(task.startswith("Стенд-2.") for task, _, _ in states) else 2
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print("ERROR " + str(exc), file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
