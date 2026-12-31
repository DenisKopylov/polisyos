#!/usr/bin/env python3
"""Потоковый поиск по CSV-реестрам рядом с этим файлом. Только Python 3.11+ stdlib."""
from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, TextIO

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_ROOT = SCRIPT_DIR / "Реестры"
DELIMITERS = (",", ";", "\t", "|")
SAMPLE_CHARS = 96 * 1024
PREVIEW_CHARS = 240
PROGRESS_ROWS = 100_000


@dataclass(frozen=True)
class Table:
    path: Path
    rel: str
    group: str
    size: int


@dataclass(frozen=True)
class ExportPlan:
    csv_header: list[str]
    column_index: dict[tuple[str, int], int]
    table_columns: dict[Path, list[tuple[str, int]]]


def is_table_file(path: Path) -> bool:
    name = path.name.casefold()
    return name.endswith(".csv") or name.endswith(".csv.gz")


def discover_tables(root: Path) -> list[Table]:
    root = root.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Каталог реестров не найден: {root}")
    tables: list[Table] = []
    for path in root.rglob("*"):
        if not path.is_file() or not is_table_file(path):
            continue
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            continue
        rel = path.relative_to(root).as_posix()
        group = path.relative_to(root).parts[0] if len(path.relative_to(root).parts) > 1 else "(корень)"
        tables.append(Table(path=path, rel=rel, group=group, size=path.stat().st_size))
    tables.sort(key=lambda item: item.rel.casefold())
    return tables


def open_text(path: Path) -> TextIO:
    """Open UTF-8 CSV text, transparently decompressing gzip files."""
    if path.name.casefold().endswith(".gz"):
        return gzip.open(path, mode="rt", encoding="utf-8-sig", newline="")
    return path.open(mode="r", encoding="utf-8-sig", newline="")


def delimiter_for(path: Path) -> str:
    """Detect a common CSV delimiter from a bounded prefix, never loading the table."""
    with open_text(path) as stream:
        sample = stream.read(SAMPLE_CHARS)
    if not sample:
        return ","

    scores: list[tuple[tuple[int, int, int, int], str]] = []
    for priority, delimiter in enumerate(DELIMITERS):
        try:
            rows: list[list[str]] = []
            reader = csv.reader(io.StringIO(sample, newline=""), delimiter=delimiter)
            for row in reader:
                if row:
                    rows.append(row)
                if len(rows) >= 20:
                    break
            if not rows:
                score = (0, 0, 0, -priority)
            else:
                first_width = len(rows[0])
                width_counts: dict[int, int] = {}
                for row in rows:
                    width_counts[len(row)] = width_counts.get(len(row), 0) + 1
                modal_width, consistent = max(width_counts.items(), key=lambda item: (item[1], item[0]))
                score = (1 if first_width > 1 else 0, first_width, consistent, modal_width - priority)
        except csv.Error:
            score = (0, 0, 0, -priority)
        scores.append((score, delimiter))
    return max(scores, key=lambda item: item[0])[1]


def read_header(reader: csv.reader) -> tuple[list[str], int, int]:
    """Return first nonblank header, its CSV-record number and ending physical line."""
    record_no = 0
    for row in reader:
        record_no += 1
        if row and any(cell.strip() for cell in row):
            return row, record_no, reader.line_num
    return [], record_no, reader.line_num


def selected_tables(root: Path, tables: list[Table], table_args: list[str] | None, group: str | None) -> list[Table]:
    chosen = tables
    if table_args:
        selected: list[Table] = []
        for raw in table_args:
            query = raw.replace("\\", "/").removeprefix("./")
            if query.isdecimal():
                index = int(query)
                if not 1 <= index <= len(tables):
                    raise ValueError(f"Номер таблицы вне списка: {query}")
                matches = [tables[index - 1]]
            else:
                matches = [t for t in tables if t.rel == query]
                if not matches:
                    by_name = [t for t in tables if Path(t.rel).name == query]
                    if len(by_name) == 1:
                        matches = by_name
                    elif len(by_name) > 1:
                        names = ", ".join(t.rel for t in by_name)
                        raise ValueError(f"Имя неоднозначно ({query}); укажите путь: {names}")
            if not matches:
                raise ValueError(f"Таблица не найдена: {raw}. Сначала выполните list.")
            selected.extend(matches)
        # Preserve registry order and avoid duplicate selection.
        selected_paths = {t.path for t in selected}
        chosen = [t for t in tables if t.path in selected_paths]
    if group:
        group_matches = [t for t in chosen if t.group == group]
        if not group_matches:
            groups = sorted({t.group for t in tables}, key=str.casefold)
            raise ValueError(f"Группа не найдена: {group}. Группы: {', '.join(groups)}")
        chosen = group_matches
    return chosen


def print_tables(tables: list[Table]) -> None:
    if not tables:
        print("Таблиц не найдено.")
        return
    print("№\tГруппа\tРазмер на диске\tТаблица (путь относительно Реестры)")
    for index, table in enumerate(tables, start=1):
        print(f"{index}\t{table.group}\t{table.size:,} B\t{table.rel}")
    print(f"Всего: {len(tables)} таблиц.")


def print_headers(tables: list[Table]) -> None:
    for table in tables:
        try:
            delimiter = delimiter_for(table.path)
            with open_text(table.path) as stream:
                reader = csv.reader(stream, delimiter=delimiter, strict=True)
                header, _, _ = read_header(reader)
        except (OSError, EOFError, UnicodeError, csv.Error, gzip.BadGzipFile) as exc:
            raise RuntimeError(f"Не удалось прочитать заголовок {table.rel}: {exc}") from exc
        print(f"\n[{table.rel}] ({len(header)} столбцов; разделитель {delimiter!r})")
        for index, label in enumerate(header, start=1):
            print(f"  {index:>3}. {label}")


COLUMN_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "address": (
        re.compile(r"(?:^|_)(?:path|filepath|file_path|source_path|location|address)(?:$|_)", re.I),
        re.compile(r"путь|адрес|файл", re.I),
    ),
    "function": (
        re.compile(r"function|method|callable|qualified_name|fqn|program_name|declaration", re.I),
        re.compile(r"функц|метод|вычислител|объявлен|программное имя|полное имя|имя функции", re.I),
        re.compile(r"(?:^|_)(?:name|имя)(?:$|_)", re.I),
    ),
    "topic": (
        re.compile(r"topic|theme|subject|question|concept|heading|title|section|family|issue", re.I),
        re.compile(r"тем|вопрос|концепц|раздел|суть|семейств|название|заголов", re.I),
    ),
    "folder": (
        re.compile(r"path|folder|directory|package|scope|area|group", re.I),
        re.compile(r"путь|папк|каталог|пакет|област|групп|участок", re.I),
    ),
}


def candidate_columns(header: list[str], kind: str) -> tuple[list[int], bool]:
    if kind == "text":
        return list(range(len(header))), False
    patterns = COLUMN_PATTERNS[kind]
    found = [index for index, label in enumerate(header) if any(pattern.search(label) for pattern in patterns)]
    # For broad or unusual schemas, search the whole record instead of silently returning no hits.
    return (found, False) if found else (list(range(len(header))), True)


def normal_address(value: str) -> str:
    return value.strip().replace("\\", "/")


def matching_cells(row: list[str], header: list[str], columns: list[int], kind: str, needle: str) -> list[tuple[int, str]]:
    hits: list[tuple[int, str]] = []
    folded_needle = needle.casefold()
    for index in columns:
        if index >= len(row):
            continue
        value = row[index]
        if kind == "address":
            matched = normal_address(value) == normal_address(needle)
        else:
            matched = folded_needle in value.casefold()
        if matched:
            label = header[index] if index < len(header) else f"лишний столбец {index + 1}"
            hits.append((index, label))
    return hits


def preview(value: str, max_chars: int = PREVIEW_CHARS) -> str:
    one_line = value.replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
    if len(one_line) > max_chars:
        return one_line[:max_chars] + "…"
    return one_line


def read_table_header(table: Table) -> tuple[str, list[str]]:
    delimiter = delimiter_for(table.path)
    try:
        with open_text(table.path) as stream:
            reader = csv.reader(stream, delimiter=delimiter, strict=True)
            header, _, _ = read_header(reader)
    except (OSError, EOFError, UnicodeError, csv.Error, gzip.BadGzipFile) as exc:
        raise RuntimeError(f"Не удалось прочитать заголовок {table.rel}: {exc}") from exc
    return delimiter, header


def build_export_plan(tables: list[Table]) -> tuple[ExportPlan, dict[Path, tuple[str, list[str]]]]:
    """Make a lossless union schema for a selection that spans multiple tables."""
    metadata = ["__source_table", "__csv_record", "__physical_line_start", "__physical_line_end"]
    reserved = set(metadata) | {"__extra_fields_json"}
    headers: dict[Path, tuple[str, list[str]]] = {}
    table_columns: dict[Path, list[tuple[str, int]]] = {}
    union: list[tuple[str, int]] = []
    seen_union: set[tuple[str, int]] = set()
    for table in tables:
        delimiter, header = read_table_header(table)
        headers[table.path] = (delimiter, header)
        counts: dict[str, int] = {}
        keys: list[tuple[str, int]] = []
        for label in header:
            counts[label] = counts.get(label, 0) + 1
            key = (label, counts[label])
            keys.append(key)
            if key not in seen_union:
                union.append(key)
                seen_union.add(key)
        table_columns[table.path] = keys

    output_names: list[str] = []
    for label, occurrence in union:
        preferred = label if occurrence == 1 else f"{label} [#{occurrence}]"
        name = preferred
        suffix = 2
        while name in reserved or name in output_names:
            name = f"source: {preferred} ({suffix})"
            suffix += 1
        output_names.append(name)
    column_index = {key: index for index, key in enumerate(union)}
    return ExportPlan(
        csv_header=[*metadata, *output_names, "__extra_fields_json"],
        column_index=column_index,
        table_columns=table_columns,
    ), headers


def prepare_export(path: Path | None, tables: list[Table]) -> TextIO | None:
    if path is None:
        return None
    output = path.expanduser().resolve()
    source_paths = {table.path.resolve() for table in tables}
    if output in source_paths:
        raise ValueError(f"Нельзя записать выборку поверх исходной таблицы: {output}")
    if output.exists():
        raise FileExistsError(f"Файл уже существует, перезапись запрещена: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    return output.open("x", encoding="utf-8-sig", newline="")


def run_search(args: argparse.Namespace, root: Path, tables: list[Table]) -> int:
    kind = next(name for name in ("address", "function", "topic", "folder", "text") if getattr(args, name) is not None)
    needle = getattr(args, kind)
    if not needle:
        raise ValueError("Строка запроса не может быть пустой.")
    if args.limit < 1 or args.offset < 0 or (args.max_rows is not None and args.max_rows < 1):
        raise ValueError("--limit должен быть > 0, --offset >= 0, --max-rows > 0.")

    export_plan: ExportPlan | None = None
    cached_headers: dict[Path, tuple[str, list[str]]] = {}
    if args.save is not None:
        export_plan, cached_headers = build_export_plan(tables)
    export_stream = prepare_export(args.save, tables)
    export_writer: csv.writer | None = None
    if export_stream is not None and export_plan is not None:
        export_writer = csv.writer(export_stream, dialect="excel", lineterminator="\n")
        export_writer.writerow(export_plan.csv_header)
    start = time.perf_counter()
    scanned = 0
    total_matches = 0
    emitted = 0
    processed_tables = 0
    stopped_for_limit = False
    stopped_for_scan_cap = False
    try:
        for table_no, table in enumerate(tables, start=1):
            if args.progress:
                print(f"[{table_no}/{len(tables)}] Читаю {table.rel}", file=sys.stderr, flush=True)
            try:
                delimiter = cached_headers[table.path][0] if table.path in cached_headers else delimiter_for(table.path)
                with open_text(table.path) as stream:
                    reader = csv.reader(stream, delimiter=delimiter, strict=True)
                    header, header_record, previous_line = read_header(reader)
                    if not header:
                        processed_tables += 1
                        continue
                    columns, fallback_all_fields = candidate_columns(header, kind)
                    if fallback_all_fields:
                        print(f"Предупреждение: в {table.rel} нет распознанных столбцов для режима {kind}; проверяю все поля.", file=sys.stderr)
                    record_no = header_record
                    table_rows = 0
                    for row in reader:
                        if args.max_rows is not None and scanned >= args.max_rows:
                            stopped_for_scan_cap = True
                            break
                        record_no += 1
                        line_start = previous_line + 1
                        line_end = reader.line_num
                        previous_line = line_end
                        scanned += 1
                        table_rows += 1
                        hits = matching_cells(row, header, columns, kind, needle)
                        if hits:
                            total_matches += 1
                            if total_matches > args.offset:
                                emitted += 1
                                print(f"[{emitted}] {table.rel} | CSV-запись {record_no} | физические строки {line_start}-{line_end}")
                                for index, label in hits:
                                    value = row[index] if index < len(row) else ""
                                    print(f"  {label}: {preview(value)}")
                                if export_writer is not None and export_plan is not None:
                                    original_values = [""] * (len(export_plan.csv_header) - 5)
                                    for source_index, key in enumerate(export_plan.table_columns[table.path]):
                                        target_index = export_plan.column_index[key]
                                        if source_index < len(row):
                                            original_values[target_index] = row[source_index]
                                    extras = row[len(header):] if len(row) > len(header) else []
                                    export_writer.writerow([table.rel, record_no, line_start, line_end, *original_values, json.dumps(extras, ensure_ascii=False)])
                                if emitted >= args.limit:
                                    stopped_for_limit = True
                                    break
                        if args.progress and table_rows and table_rows % PROGRESS_ROWS == 0:
                            elapsed = time.perf_counter() - start
                            print(f"  {table.rel}: {table_rows:,} записей; {elapsed:.1f} с", file=sys.stderr, flush=True)
                    processed_tables += 1
                    if stopped_for_limit or stopped_for_scan_cap:
                        break
            except (OSError, EOFError, UnicodeError, csv.Error, gzip.BadGzipFile) as exc:
                line = getattr(locals().get("reader"), "line_num", "?")
                raise RuntimeError(f"Ошибка в {table.rel}, около физической строки {line}: {exc}") from exc
    finally:
        if export_stream is not None:
            export_stream.close()

    elapsed = time.perf_counter() - start
    rate = scanned / elapsed if elapsed else 0.0
    print(f"Совпадений в прочитанной части: {total_matches:,}; показано/сохранено: {emitted:,}; строк данных просмотрено: {scanned:,}; таблиц затронуто: {processed_tables}; время: {elapsed:.3f} с ({rate:,.0f} строк/с).", file=sys.stderr)
    if stopped_for_scan_cap:
        print(f"Остановлено по --max-rows={args.max_rows}; результаты неполные.", file=sys.stderr)
    elif not stopped_for_limit and tables:
        print("Достигнут конец выбранных таблиц.", file=sys.stderr)
    if args.save is not None:
        print(f"Выборка сохранена: {args.save.expanduser().resolve()} ({emitted} строк данных).", file=sys.stderr)
    if emitted == 0:
        print("Совпадений на этой странице нет.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="поиск.py",
        description="Потоковый поиск по CSV и CSV.GZ в каталоге Реестры рядом с утилитой.",
    )
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="каталог Реестры (по умолчанию рядом с поиск.py)")
    commands = parser.add_subparsers(dest="command", required=True)

    list_cmd = commands.add_parser("list", help="список таблиц и групп")
    list_cmd.add_argument("--group", help="показать только эту группу")

    headers_cmd = commands.add_parser("headers", help="заголовки столбцов выбранных таблиц")
    headers_cmd.add_argument("--table", action="append", help="путь относительно Реестры, номер из list или уникальное имя; можно повторять")
    headers_cmd.add_argument("--group", help="показать заголовки таблиц этой группы")

    search_cmd = commands.add_parser("search", help="поиск по адресу, функции, теме, папке или всем полям")
    query = search_cmd.add_mutually_exclusive_group(required=True)
    query.add_argument("--address", help="точный адрес в адресных столбцах; сравнение с учётом регистра")
    query.add_argument("--function", help="подстрока в столбцах функций, методов и имён")
    query.add_argument("--topic", help="подстрока в столбцах тем, вопросов и заголовков")
    query.add_argument("--folder", help="подстрока в столбцах путей, каталогов и областей")
    query.add_argument("--text", help="подстрока в любом столбце")
    search_cmd.add_argument("--table", action="append", help="путь относительно Реестры, номер из list или уникальное имя; можно повторять")
    search_cmd.add_argument("--group", help="искать только в этой группе")
    search_cmd.add_argument("--limit", type=int, default=50, help="максимум результатов на страницу (по умолчанию 50)")
    search_cmd.add_argument("--offset", type=int, default=0, help="пропустить столько совпадений для следующей страницы")
    search_cmd.add_argument("--max-rows", type=int, help="жёсткий предел прочитанных строк данных по всем таблицам")
    search_cmd.add_argument("--save", type=Path, help="создать новый CSV с текущей страницей; существующий файл не перезаписывается")
    search_cmd.add_argument("--progress", action="store_true", help="показывать ход чтения в stderr")
    return parser


def main(argv: list[str] | None = None) -> int:
    if sys.version_info < (3, 11):
        print("Требуется Python 3.11 или новее.", file=sys.stderr)
        return 2
    csv.field_size_limit(sys.maxsize)
    parser = build_parser()
    args = parser.parse_args(argv)
    root = args.root.expanduser().resolve()
    try:
        tables = discover_tables(root)
        if args.command == "list":
            chosen = [t for t in tables if t.group == args.group] if args.group else tables
            if args.group and not chosen:
                groups = sorted({t.group for t in tables}, key=str.casefold)
                raise ValueError(f"Группа не найдена: {args.group}. Группы: {', '.join(groups)}")
            print_tables(chosen)
            print("Группы: " + ", ".join(sorted({t.group for t in tables}, key=str.casefold)))
            return 0
        if args.command == "headers":
            chosen = selected_tables(root, tables, args.table, args.group)
            print_headers(chosen)
            return 0
        chosen = selected_tables(root, tables, args.table, args.group)
        if not chosen:
            raise ValueError("Выбранных таблиц нет.")
        return run_search(args, root, chosen)
    except (FileNotFoundError, FileExistsError, ValueError, RuntimeError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
