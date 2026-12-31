#!/usr/bin/env python3
"""Verify the self-contained PolicyOS documentation-plan annex."""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import re
import subprocess
from pathlib import Path, PurePosixPath

HERE = Path(__file__).resolve().parent
EXPECTED_COMMIT = "e8a0de994de9e4846f515b0244653ef6f1c54080"
REQUIRED = {
    "Полный реестр файлов.csv.gz": 18_928,
    "Карта authored Markdown.csv.gz": 4_120,
    "Индекс fenced примеров.csv.gz": 7_807,
    "План документации.csv": 37,
}
DOC_EXT = {".md", ".mdx", ".markdown", ".mdc", ".rst", ".adoc", ".ipynb"}
GUIDE_STEMS = {"README", "CONTRIBUTING", "AGENTS", "SECURITY", "SUPPORT", "CHANGELOG", "CODE_OF_CONDUCT"}
EXAMPLE_DIRS = {"examples", "example", "tutorials", "tutorial", "quickstart", "quickstarts", "cookbook", "notebooks", "demos", "demo", "samples", "sample"}


def read_rows(path: Path) -> list[dict[str, str]]:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def selection(path: str) -> bool:
    pp = PurePosixPath(path)
    if not path.startswith("policy-engine/"):
        return False
    if path.startswith("policy-engine/docs/"):
        return True
    ext = pp.suffix.lower()
    stem = pp.name.split(".", 1)[0].upper()
    if ext in DOC_EXT or stem in GUIDE_STEMS:
        return True
    is_example = any(part.casefold() in EXAMPLE_DIRS for part in pp.parts[:-1])
    return is_example and ext in {".py", ".pyi", ".js", ".jsx", ".mjs", ".ts", ".tsx", ".sh", ".yaml", ".yml", ".json", ".toml", ".ipynb"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, help="Optional checkout containing the pinned source commit")
    args = parser.parse_args()
    for name, count in REQUIRED.items():
        rows = read_rows(HERE / name)
        if len(rows) != count:
            raise SystemExit(f"{name}: expected {count} rows, found {len(rows)}")
        if name.endswith(".csv.gz"):
            keys = [r["path"] if "path" in r else r["source_path"] for r in rows]
            if name == "Индекс fenced примеров.csv.gz":
                keys = [r["source_path"] + ":" + r["start_line"] for r in rows]
            if len(set(keys)) != len(keys):
                raise SystemExit(f"{name}: duplicate record key")
    files = read_rows(HERE / "Полный реестр файлов.csv.gz")
    if len({r["path"] for r in files}) != len(files):
        raise SystemExit("file inventory contains duplicate paths")
    markdown = read_rows(HERE / "Карта authored Markdown.csv.gz")
    example_keys = {(r["source_path"], r["git_blob"]) for r in read_rows(HERE / "Индекс fenced примеров.csv.gz")}
    markdown_keys = {(r["path"], r["git_blob"]) for r in markdown}
    if not example_keys <= markdown_keys:
        raise SystemExit("example index contains an unknown source page")
    plan = read_rows(HERE / "План документации.csv")
    task_ids = {r["ID"] for r in plan}
    if len(task_ids) != len(plan) or any(r["Лейн"] not in {"06", "27", "28"} for r in plan):
        raise SystemExit("task IDs or lanes are invalid")
    required_fields = ("Задача", "Группа параллельности", "Объём", "Работа", "Выход", "Критерий приёмки", "Свидетельство", "Риск и граница")
    for row in plan:
        if any(not row[field].strip() for field in required_fields):
            raise SystemExit(f"task {row['ID']} has an empty required field")
        missing_dependencies = set(row["Зависимости"].split()) - task_ids
        if missing_dependencies:
            raise SystemExit(f"task {row['ID']} has unknown dependencies: {sorted(missing_dependencies)}")
    visiting: set[str] = set()
    visited: set[str] = set()
    by_id = {row["ID"]: row for row in plan}
    def visit(task_id: str) -> None:
        if task_id in visiting:
            raise SystemExit(f"task dependency cycle includes {task_id}")
        if task_id in visited:
            return
        visiting.add(task_id)
        for dependency in by_id[task_id]["Зависимости"].split():
            visit(dependency)
        visiting.remove(task_id)
        visited.add(task_id)
    for task_id in sorted(task_ids):
        visit(task_id)
    summary = json.loads((HERE / "Снимок охвата.json").read_text(encoding="utf-8"))
    if summary["source_commit"] != EXPECTED_COMMIT:
        raise SystemExit("snapshot pin differs from the recorded source")
    if summary["selected_tracked_files"] != len(files) or summary["fenced_code_examples"] != REQUIRED["Индекс fenced примеров.csv.gz"]:
        raise SystemExit("summary counts differ from the registers")
    if args.repo:
        raw = subprocess.check_output(
            ["git", "-C", str(args.repo), "ls-tree", "-rz", "--full-tree", EXPECTED_COMMIT, "--", "."]
        )
        tree: dict[str, tuple[str, str]] = {}
        for rec in raw.split(b"\0"):
            if not rec:
                continue
            meta, rawpath = rec.split(b"\t", 1)
            mode, typ, oid = meta.decode().split()
            if typ != "blob":
                continue
            path = rawpath.decode("utf-8", "surrogateescape")
            if selection(path):
                tree[path] = (oid, mode)
        expected = {r["path"]: (r["git_blob"], r["mode"]) for r in files}
        if tree != expected:
            missing, extra = set(tree) - set(expected), set(expected) - set(tree)
            wrong = {p for p in set(tree) & set(expected) if tree[p] != expected[p]}
            raise SystemExit(f"source mismatch: missing={len(missing)} extra={len(extra)} changed={len(wrong)}")
    print(json.dumps({"status": "PASS", "files": len(files), "markdown": len(markdown), "example_blocks": REQUIRED["Индекс fenced примеров.csv.gz"], "example_source_pages": len(example_keys), "tasks": len(plan)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
