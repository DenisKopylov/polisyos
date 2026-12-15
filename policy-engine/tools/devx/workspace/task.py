"""Hand off a scoped change in one shared checkout without changing Git state."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import unicodedata
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tools.lib.fs import atomic_write_bytes, external_output_directory
from tools.lib.output import ToolResult, format_tool_result

from . import doctor

_MAX_RECORD = 64 * 1024
_MAX_PATCH = 16 * 1024 * 1024


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _text(value: object, limit: int = 512) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\0" in value:
        raise ValueError("expected a short nonempty text field")
    return value


def _read(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError(f"expected a single owned regular file: {path}")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"oversized input: {path}")
    return data


def _git(root: Path, *args: str, patch: bytes = b"", allow_difference: bool = False) -> bytes:
    result = subprocess.run(
        ["git", "--no-optional-locks", "--literal-pathspecs", "-C", str(root), *args],
        capture_output=True,
        input=patch,
        check=False,
    )
    if result.returncode and not (allow_difference and result.returncode == 1):
        raise ValueError(f"git {args[0]} failed: {result.stderr.decode(errors='replace')[:400]}")
    return result.stdout


def _path_key(name: str) -> str:
    # The same spelling can name the same file in two Mac application contexts.
    return unicodedata.normalize("NFC", name).casefold()


def _check_peers(directory: Path, name: str, files: list[str], resources: list[str]) -> str | None:
    """Inspect the coordinator's current records, without reserving or locking Git."""
    requested = {_path_key(f) for f in files}
    for peer in directory.glob("*.json"):
        if peer.name == name:
            continue
        record = json.loads(_read(peer, _MAX_RECORD))
        if not isinstance(record, dict) or record.get("state") not in {"active", "finished"}:
            raise ValueError(f"invalid peer record: {peer.name}")
        if record["state"] == "finished":
            continue
        other = {_path_key(f) for f in record["assignment"]["files"]}
        if any(
            a == b or a.startswith(b + "/") or b.startswith(a + "/")
            for a in requested
            for b in other
        ):
            return peer.stem
        if set(resources).intersection(record["resources"]):
            raise ValueError(f"shared resource in use by {peer.stem}")
    return None


def _changes(root: Path, files: list[str]) -> tuple[list[str], bytes]:
    if _git(root, "diff", "--cached", "--name-only", "-z", "--", *files):
        raise ValueError("coordinator index contains assigned changes")
    tracked = set(os.fsdecode(_git(root, "ls-files", "-z", "--", *files)).split("\0"))
    changes: list[str] = []
    patch = bytearray()
    flags = (
        "--binary",
        "--full-index",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--src-prefix=a/",
        "--dst-prefix=b/",
    )
    for name in files:
        path = root / name
        if path.exists() and path.stat().st_size > _MAX_PATCH:
            raise ValueError(f"assigned file too large for a local patch: {name}")
        if name in tracked:
            delta = _git(root, "diff", *flags, "HEAD", "--", name)
        elif path.exists():
            if _git(root, "ls-files", "-oi", "--exclude-standard", "-z", "--", name):
                raise ValueError(f"ignored path cannot be exported: {name}")
            delta = _git(
                root, "diff", "--no-index", *flags, "--", os.devnull, name, allow_difference=True
            )
        else:
            continue
        if delta:
            changes.append(name)
            patch.extend(delta)
            if len(patch) > _MAX_PATCH:
                raise ValueError("patch exceeds local handoff limit")
    return changes, bytes(patch)


def _validate_continuation(record: dict[str, Any], binding: dict[str, Any]) -> None:
    profile = binding["assignment"]
    previous = record["assignment"]
    if isinstance(previous, dict) and any(
        previous.get(k) != profile[k] for k in ("tools", "node_executable")
    ):
        raise ValueError(
            f"changed assignment environment: actual Node={profile['node_executable']}, "
            f"actual tools={profile['tools']}"
        )
    if record["state"] != "active" or any(record[k] != v for k, v in binding.items()):
        raise ValueError("closed or changed assignment, environment or repository")
    fields = {"state", "commands", "next", "pending", "limitation", "changed", "patch_sha256"}
    if record.keys() != fields.union(binding):
        raise ValueError("unexpected continuation fields")
    _text(record["next"])
    for key in ("pending", "limitation"):
        if record[key] is not None:
            _text(record[key])
    if not isinstance(record["commands"], list) or not isinstance(record["changed"], list):
        raise ValueError("invalid command or change history")
    if not set(record["changed"]) <= set(binding["assignment"]["files"]):
        raise ValueError("changed files outside assignment")
    for item in record["commands"]:
        if (
            not isinstance(item, dict)
            or set(item) != {"command", "exit_code", "provenance"}
            or item["provenance"] != "consumer_asserted"
            or type(item["exit_code"]) is not int
        ):
            raise ValueError("invalid command fields")
        _text(item["command"])


def _saved_patch(directory: Path, task_id: str, record: dict[str, Any]) -> bytes:
    sha = record["patch_sha256"]
    if sha is None:
        return b""
    if not re.fullmatch("[0-9a-f]{64}", sha):
        raise ValueError("invalid patch identity")
    data = _read(directory / f"{task_id}-{sha}.patch", _MAX_PATCH)
    if _digest(data) != sha:
        raise ValueError("patch digest mismatch")
    rows = _git(Path(record["assignment"]["root"]), "apply", "--numstat", "-z", "-", patch=data)
    actual = [os.fsdecode(row.split(b"\t", 2)[-1]) for row in rows.split(b"\0") if row]
    if not actual or sorted(actual) != sorted(record["changed"]):
        raise ValueError("patch paths differ from checkpoint")
    return data


def _handoff(args: argparse.Namespace) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", args.id):
        raise ValueError("invalid task identifier")
    files = sorted(_text(name) for name in args.allow)
    resources = sorted({_text(label, 96) for label in args.resource})
    if len({_path_key(f) for f in files}) != len(files):
        raise ValueError("duplicate file scope")
    requested = doctor.Assignment(args.base, _text(args.owner, 128), tuple(files), args.node)
    code, report = doctor.admission_report("resume", args.branch, args.root, requested)
    args.observed_head = next(
        (
            row.get("live", {}).get("head")
            for row in report["registrations"]
            if row.get("worktree") == args.root
        ),
        None,
    )
    if code:
        details = report["findings"] or report["unresolved_inputs"]
        observed = report.get("assignment", {})
        tools = observed.get("tools", {})
        failed = [t["detail"] for t in tools.values() if not t["ok"]]
        if "node" in tools and not tools["node"]["ok"]:
            failed.append(f"actual Node={observed['node_executable']}")
        raise ValueError(str([*details, *failed]))
    root = Path(args.root)
    directory = external_output_directory(args.output_dir, source_root=root, require_empty=False)
    if not directory.is_dir():
        raise ValueError("use an existing external directory")
    path = directory / f"{args.id}.json"
    profile = report["assignment"]
    git_dir = (root / ".git").stat()
    binding = {
        "assignment": profile,
        "resources": resources,
        "output_dir": str(directory),
        "id": args.id,
        "checkout_identity": [report["path_state"][key] for key in ("device", "inode")],
        "git_identity": [git_dir.st_dev, git_dir.st_ino],
    }
    if args.action == "start":
        if path.exists() or path.is_symlink() or args.expect is not None:
            raise ValueError("an assignment already exists or a prior digest was supplied")
        record: dict[str, Any] = {
            **binding,
            "commands": [],
            "state": "active",
            "patch_sha256": None,
            "changed": [],
            "next": "Inspect the assigned files",
            "pending": None,
            "limitation": None,
        }
    else:
        raw = _read(path, _MAX_RECORD)
        if _digest(raw) != args.expect:
            raise ValueError("expected the last coordinator-held record digest")
        record = json.loads(raw)
        _validate_continuation(record, binding)
    peer = _check_peers(directory, path.name, files, resources)
    if args.proposal_sha256 is not None:
        if args.action != "start" or peer is None:
            raise ValueError("a proposal requires a conflicting start request")
        # The author supplied these bytes outside the checkout. Return their
        # identity for review without creating an assignment or applying them.
        proposal = {**record, "patch_sha256": args.proposal_sha256, "changed": files}
        _saved_patch(directory, args.id, proposal)
        return {
            "status": "refused",
            "reason": f"path conflict with {peer}",
            "root": str(root),
            "base": args.base,
            "head": profile["head"],
            "proposal": {
                "path": str(directory / f"{args.id}-{args.proposal_sha256}.patch"),
                "sha256": args.proposal_sha256,
                "author": profile["owner"],
                "files": files,
            },
        }
    if peer is not None:
        raise ValueError(f"path conflict with {peer}: return proposal without writing")
    previous = _saved_patch(directory, args.id, record)
    changed, patch = _changes(root, files)
    if args.action == "start" and changed:
        raise ValueError(f"pre-existing changes on assigned paths: {changed}")
    if args.action == "resume":
        if any(
            x is not None
            for x in (args.command, args.exit_code, args.next, args.pending, args.limitation)
        ):
            raise ValueError("resume only reads the last checkpoint")
        if patch != previous:
            if patch or not previous:
                raise ValueError("working changes differ from checkpoint")
            _git(root, "apply", "--check", "--binary", "-", patch=previous)
            recovery = "coordinator_apply_required"
        else:
            recovery = "in_place"
        return {"status": "resumed", "sha256": _digest(raw), "record": record, "recovery": recovery}
    if previous and not patch:
        raise ValueError("saved changes absent: review the checkpoint before replacing it")
    if (args.command is None) != (args.exit_code is None):
        raise ValueError("supply command and exit code together")
    if args.command is not None:
        record["commands"].append(
            {
                "command": _text(args.command),
                "exit_code": args.exit_code,
                "provenance": "consumer_asserted",
            }
        )
    for key in ("next", "pending", "limitation"):
        value = getattr(args, key)
        if value is not None:
            record[key] = _text(value)
    if args.action == "finish":
        record["state"] = "finished"
    record["changed"] = changed
    record["patch_sha256"] = _digest(patch) if patch else None
    data = (json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    if len(data) > _MAX_RECORD:
        raise ValueError("continuation record too large")
    if _git(root, "rev-parse", "--verify", "HEAD").decode().strip() != args.base:
        raise ValueError("HEAD changed during checkpoint")
    if patch:
        sink = directory / f"{args.id}-{_digest(patch)}.patch"
        if sink.exists() or sink.is_symlink():
            if _read(sink, _MAX_PATCH) != patch:
                raise ValueError("existing patch was changed")
        else:
            with sink.open("xb") as handle:
                handle.write(patch)
    atomic_write_bytes(path, data)
    status = {"start": "started", "checkpoint": "checkpointed", "finish": "finished"}
    return {"status": status[args.action], "sha256": _digest(data), "record": record}


def _summary(result: dict[str, Any]) -> ToolResult:
    """Project a verified local checkpoint onto bounded, flat transfer fields."""
    record = result["record"]
    assignment = record["assignment"]
    data = {
        "id": _text(record["id"], 80),
        "base": _text(assignment["base"], 64),
        "sha256": _text(result["sha256"], 64),
        "record_file": f"{record['id']}.json",
        "next": _text(record["next"]),
        "recovery": _text(result["recovery"], 64),
    }
    for name in ("python", "uv", "node"):
        if name in assignment["tools"]:
            data[name] = _text(assignment["tools"][name]["detail"])
    if record["commands"]:
        observation = record["commands"][-1]
        data["command"] = _text(observation["command"])
        data["command_provenance"] = observation["provenance"]
        code = observation["exit_code"]
        if not -(2**31) <= code < 2**31:
            raise ValueError("exit code outside signed 32-bit range")
        return ToolResult.ok("workspace.task", "resumed", **data, command_exit=code)
    return ToolResult.ok("workspace.task", "resumed", **data)


def main(argv: Sequence[str] | None = None) -> int:
    """Check a workspace assignment or save a bounded, externally held handoff."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "checkpoint", "resume", "finish"))
    parser.add_argument("--output-dir", type=Path, required=True)
    for flag in ("id", "root", "branch", "base", "owner"):
        parser.add_argument("--" + flag, required=True)
    parser.add_argument("--allow", action="append", required=True)
    parser.add_argument("--resource", action="append", default=[])
    parser.add_argument("--node", action="store_true")
    parser.add_argument("--expect")
    parser.add_argument("--proposal-sha256", help="Identify a submitted, unapplied conflict patch")
    parser.add_argument("--next")
    parser.add_argument("--pending", help="Checks still outstanding")
    parser.add_argument("--limitation", help="Known limit on this handoff")
    parser.add_argument("--command")
    parser.add_argument("--exit-code", type=int)
    parser.add_argument("--summary", action="store_true", help="Return only short resume fields")
    args = parser.parse_args(argv)
    if args.summary and args.action != "resume":
        parser.error("--summary requires resume")
    try:
        result = _handoff(args)
        if args.summary:
            print(format_tool_result(_summary(result), "json"), end="")
            return 0
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as exc:
        if args.summary:
            failure = ToolResult.failed("workspace.task", "Local checkpoint refused")
            print(format_tool_result(failure, "json"), end="")
            return 1
        print(
            json.dumps(
                {
                    "status": "refused",
                    "reason": str(exc),
                    "root": args.root,
                    "base": args.base,
                    "head": getattr(args, "observed_head", None),
                    "record_path": str(args.output_dir / f"{args.id}.json"),
                }
            )
        )
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result["status"] == "refused" else 0


if __name__ == "__main__":
    sys.exit(main())
