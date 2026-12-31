#!/usr/bin/env python3
"""Read-only navigator for the plan's compact grounds catalog."""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import re
import sys
import unicodedata
import zlib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Sequence, TextIO


# Copy this file next to the plan's Основания directory before running it.
ROOT = Path(__file__).resolve().parent
CATALOG_RELATIVE = PurePosixPath("Основания/Каталог.csv")
TEXT_EXTENSIONS = frozenset({"txt", "md", "json", "jsonl", "csv", "tsv"})
DISPLAY_WINDOW = 1200
DEFAULT_LIMIT = 20
MAX_LIMIT = 100
ID_PATTERN = re.compile(r"[0-9]{4}\Z")

REQUIRED_COLUMNS = (
    "Номер материала",
    "Группа",
    "Связанные блоки",
    "Исходный путь записи",
    "Байт на входе",
    "Хеш исходника SHA256",
    "Хранение",
    "Файл комплекта",
    "Пояснение",
    "SHA256 файла комплекта",
)


class NavigatorError(ValueError):
    """A catalog or material cannot be safely read by this navigator."""


@dataclass(frozen=True)
class Bundle:
    """A validated catalog package description."""

    relative_path: PurePosixPath
    extension: str
    compressed: bool


def normalize_text(value: str) -> str:
    """Normalize Unicode and Cyrillic case for search."""
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return normalized.replace("ё", "е")


def normalize_identifier(raw: str) -> str:
    """Return a four-digit material number from one to four ASCII digits."""
    if not re.fullmatch(r"[0-9]{1,4}", raw):
        raise NavigatorError("номер материала — от одной до четырёх ASCII-цифр")
    return raw.zfill(4)


def _root_path() -> Path:
    try:
        root = Path(ROOT).resolve(strict=True)
    except OSError as exc:
        raise NavigatorError(f"корень плана недоступен: {exc}") from exc
    if not root.is_dir():
        raise NavigatorError("корень плана не является каталогом")
    return root


def _fixed_path(relative: PurePosixPath) -> Path:
    """Resolve a fixed relative path while refusing symlink escapes."""
    if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
        raise NavigatorError("недопустимый относительный путь")
    root = _root_path()
    candidate = root.joinpath(*relative.parts)
    if candidate.is_symlink():
        raise NavigatorError("символьные ссылки не читаются")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise NavigatorError(f"файл недоступен: {relative.as_posix()} ({exc})") from exc
    if root not in resolved.parents:
        raise NavigatorError("путь выходит за корень плана")
    if not resolved.is_file():
        raise NavigatorError(f"это не обычный файл: {relative.as_posix()}")
    return resolved


def load_catalog() -> list[dict[str, str]]:
    """Load the fixed catalog and validate its columns and material IDs."""
    catalog_path = _fixed_path(CATALOG_RELATIVE)
    try:
        with catalog_path.open("r", encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            if reader.fieldnames is None:
                raise NavigatorError("каталог пуст")
            missing = [name for name in REQUIRED_COLUMNS if name not in reader.fieldnames]
            if missing:
                raise NavigatorError("в каталоге нет полей: " + ", ".join(missing))
            rows: list[dict[str, str]] = []
            seen: set[str] = set()
            for line_number, source_row in enumerate(reader, start=2):
                if None in source_row:
                    raise NavigatorError(f"лишние поля в строке каталога {line_number}")
                row = {
                    key: value if value is not None else ""
                    for key, value in source_row.items()
                    if key is not None
                }
                number = row["Номер материала"]
                if not ID_PATTERN.fullmatch(number):
                    raise NavigatorError(
                        f"неверный номер материала в строке каталога {line_number}"
                    )
                if number in seen:
                    raise NavigatorError(f"номер материала повторяется: {number}")
                seen.add(number)
                rows.append(row)
    except (OSError, UnicodeError, csv.Error) as exc:
        raise NavigatorError(f"не удалось прочитать каталог: {exc}") from exc
    return rows


def _bundle_description(row: dict[str, str]) -> Bundle | None:
    """Validate the catalog-declared relative package path without opening it."""
    raw = row.get("Файл комплекта", "")
    if not raw:
        return None
    if (
        raw != raw.strip()
        or "\\" in raw
        or ":" in raw
        or any(unicodedata.category(char) in {"Cc", "Cf"} for char in raw)
    ):
        raise NavigatorError("путь комплекта должен быть относительным POSIX-путём")
    relative = PurePosixPath(raw)
    if (
        relative.as_posix() != raw
        or relative.is_absolute()
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise NavigatorError("путь комплекта должен быть каноническим и не выходить из корня")
    name = relative.name
    compressed = name.casefold().endswith(".gz")
    inner_name = name[:-3] if compressed else name
    if "." not in inner_name:
        raise NavigatorError("неизвестное расширение файла комплекта")
    extension = inner_name.rsplit(".", 1)[1].casefold()
    return Bundle(relative, extension, compressed)


def _open_material(bundle: Bundle) -> Path:
    """Open only the selected catalog path, confined to the plan and without symlinks."""
    root = _root_path()
    candidate = root
    for part in bundle.relative_path.parts:
        candidate = candidate / part
        if candidate.is_symlink():
            raise NavigatorError("символьные ссылки не читаются")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise NavigatorError(
            f"файл комплекта отсутствует или недоступен: {bundle.relative_path.as_posix()}"
        ) from exc
    if root not in resolved.parents or not resolved.is_file():
        raise NavigatorError("файл комплекта выходит за корень плана или не является файлом")
    return resolved


def _visible(value: str) -> str:
    """Render control and formatting characters visibly in a terminal."""
    result: list[str] = []
    for char in value:
        if unicodedata.category(char) in {"Cc", "Cf"}:
            codepoint = ord(char)
            result.append(f"\\u{codepoint:04x}" if codepoint <= 0xFFFF else f"\\U{codepoint:08x}")
        else:
            result.append(char)
    return "".join(result)


def _window(value: str, offset: int) -> tuple[str, bool]:
    """Return a bounded character window and whether content was omitted."""
    end = min(len(value), offset + DISPLAY_WINDOW)
    piece = value[offset:end]
    omitted = offset > 0 or end < len(value)
    if offset > 0:
        piece = "…" + piece
    if end < len(value):
        piece += "…"
    return piece, omitted


def _metadata(row: dict[str, str]) -> None:
    print(f"Материал: {row['Номер материала']}")
    for key in REQUIRED_COLUMNS[1:]:
        value = row.get(key, "") or "—"
        visible = _visible(value)
        if len(visible) > 600:
            visible = visible[:599] + "…"
        print(f"{key}: {visible}")


def _catalog_extension(row: dict[str, str]) -> tuple[str, bool] | None:
    """Get a safe extension/compression pair for coverage reporting."""
    bundle = _bundle_description(row)
    if bundle is None:
        return None
    return bundle.extension, bundle.compressed


def _print_coverage(rows: list[dict[str, str]]) -> None:
    """Report exact catalog-declared format coverage without opening packages."""
    supported: Counter[str] = Counter()
    unsupported: Counter[str] = Counter()
    missing = 0
    invalid = 0
    for row in rows:
        try:
            item = _catalog_extension(row)
        except NavigatorError:
            invalid += 1
            continue
        if item is None:
            missing += 1
            continue
        extension, compressed = item
        label = extension + (".gz" if compressed else "")
        if extension in TEXT_EXTENSIONS:
            supported[label] += 1
        else:
            unsupported[label] += 1
    supported_total = sum(supported.values())
    unsupported_total = sum(unsupported.values())
    print(
        "Охват по полю «Файл комплекта» (содержимое не проверялось): "
        f"{len(rows)} материалов; текстовые форматы {supported_total}; "
        f"без файла {missing}; неподдерживаемые форматы {unsupported_total}; "
        f"отклонённые пути комплекта {invalid}."
    )
    if supported:
        parts = ", ".join(
            f"{name}: {count}" for name, count in sorted(supported.items())
        )
        print(f"  Читаемые форматы: {parts}.")
    if unsupported:
        parts = ", ".join(
            f"{name}: {count}" for name, count in sorted(unsupported.items())
        )
        print(f"  Просмотр содержимого не поддерживается: {parts}.")


def _short(value: str, max_chars: int = 240) -> str:
    visible = _visible(value)
    if len(visible) <= max_chars:
        return visible
    return visible[: max_chars - 1] + "…"


def command_list(rows: list[dict[str, str]], query: str | None, limit: int) -> None:
    """List catalog entries, optionally searching catalog metadata."""
    _print_coverage(rows)
    needle = normalize_text(query) if query is not None else None
    matches = [
        row
        for row in rows
        if needle is None
        or needle
        in normalize_text(" ".join(str(value) for value in row.values()))
    ]
    print(f"Совпадений в каталоге: {len(matches)}; показано не более {limit}.")
    for row in matches[:limit]:
        number = row["Номер материала"]
        group = _short(row["Группа"], 60)
        storage = _short(row["Хранение"], 50)
        source = _short(row["Исходный путь записи"], 100)
        packaged = _short(row["Файл комплекта"] or "—", 110)
        explanation = _short(row["Пояснение"], 180)
        print(
            f"{number} | {group} | {storage} | источник: {source} | "
            f"комплект: {packaged} | {explanation}"
        )


def _open_text(path: Path, compressed: bool) -> TextIO:
    if compressed:
        return gzip.open(path, "rt", encoding="utf-8-sig", errors="replace", newline="")
    return path.open("r", encoding="utf-8-sig", errors="replace", newline="")


def _render_lines(
    stream: TextIO,
    *,
    start_row: int,
    limit: int,
    offset: int,
    needle: str | None,
) -> tuple[int, bool]:
    shown = 0
    reached_eof = True
    for line_number, raw_line in enumerate(stream, start=1):
        if line_number < start_row:
            continue
        line = raw_line.rstrip("\r\n")
        if needle is not None and needle not in normalize_text(line):
            continue
        visible = _visible(line)
        piece, omitted = _window(visible, offset)
        suffix = f" [окно символов с {offset}; всего {len(visible)}]" if omitted else ""
        print(f"{line_number}: {piece}{suffix}")
        shown += 1
        if shown >= limit:
            reached_eof = False
            break
    return shown, reached_eof


def _render_csv(
    stream: TextIO,
    *,
    extension: str,
    start_row: int,
    limit: int,
    offset: int,
    needle: str | None,
) -> tuple[int, bool]:
    delimiter = "\t" if extension == "tsv" else ","
    reader = csv.reader(stream, delimiter=delimiter)
    try:
        header = next(reader)
    except StopIteration:
        print("Таблица пуста.")
        return 0, True
    except csv.Error as exc:
        raise NavigatorError(f"ошибка чтения заголовка таблицы: {exc}") from exc

    shown = 0
    reached_eof = True
    try:
        for record_number, record in enumerate(reader, start=1):
            if record_number < start_row:
                continue
            if needle is not None and needle not in normalize_text("\t".join(record)):
                continue
            rendered_fields: list[str] = []
            field_count = max(len(header), len(record))
            for index in range(field_count):
                name = header[index] if index < len(header) else f"поле {index + 1}"
                value = record[index] if index < len(record) else ""
                rendered_fields.append(
                    f"{json.dumps(_visible(name), ensure_ascii=False)}: "
                    f"{json.dumps(_visible(value), ensure_ascii=False)}"
                )
            rendered = " | ".join(rendered_fields)
            piece, omitted = _window(rendered, offset)
            suffix = (
                f" [окно символов с {offset}; всего {len(rendered)}]"
                if omitted
                else ""
            )
            print(f"Запись {record_number}: {piece}{suffix}")
            shown += 1
            if shown >= limit:
                reached_eof = False
                break
    except (csv.Error, zlib.error) as exc:
        raise NavigatorError(f"ошибка чтения таблицы: {exc}") from exc
    return shown, reached_eof


def command_show(
    rows: list[dict[str, str]],
    raw_identifier: str,
    *,
    start_row: int,
    limit: int,
    query: str | None,
    offset: int,
) -> None:
    """Show bounded text from one catalog material."""
    identifier = normalize_identifier(raw_identifier)
    row = next((item for item in rows if item["Номер материала"] == identifier), None)
    if row is None:
        raise NavigatorError(f"материал {identifier} отсутствует в каталоге")
    _metadata(row)

    bundle = _bundle_description(row)
    if bundle is None:
        print("Содержимое не включено в комплект; доступна только запись каталога.")
        return
    if bundle.extension not in TEXT_EXTENSIONS:
        print(
            f"Формат содержимого «{bundle.extension}» этим текстовым навигатором "
            "не открывается."
        )
        return
    path = _open_material(bundle)
    format_label = bundle.extension.upper()
    compression_label = "gzip" if bundle.compressed else "без сжатия"
    print(
        f"Формат содержимого: {format_label}, {compression_label}; "
        f"начало с записи/строки {start_row}; лимит {limit}; смещение {offset}."
    )
    if query is not None:
        print("Фильтр применяется к полной строке или записи до ограничения окна.")
    needle = normalize_text(query) if query is not None else None
    with _open_text(path, bundle.compressed) as stream:
        if bundle.extension in {"csv", "tsv"}:
            shown, reached_eof = _render_csv(
                stream,
                extension=bundle.extension,
                start_row=start_row,
                limit=limit,
                offset=offset,
                needle=needle,
            )
        else:
            shown, reached_eof = _render_lines(
                stream,
                start_row=start_row,
                limit=limit,
                offset=offset,
                needle=needle,
            )
    if shown == 0:
        print("Подходящих строк или записей в указанном окне нет.")
    if reached_eof:
        print("Достигнут конец выбранного материала.")
    else:
        print(
            "Остановлено на лимите; более поздние строки или совпадения "
            "этого материала не проверялись."
        )


def _positive_integer(raw: str) -> int:
    try:
        value = int(raw, 10)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("нужно целое число") from exc
    if value < 1:
        raise argparse.ArgumentTypeError("значение должно быть не меньше 1")
    return value


def _offset_integer(raw: str) -> int:
    try:
        value = int(raw, 10)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("нужно целое число") from exc
    if value < 0:
        raise argparse.ArgumentTypeError("смещение не может быть отрицательным")
    return value


def _limit_integer(raw: str) -> int:
    try:
        value = int(raw, 10)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("нужно целое число") from exc
    if not 1 <= value <= MAX_LIMIT:
        raise argparse.ArgumentTypeError(f"лимит должен быть от 1 до {MAX_LIMIT}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Навигация по каталогизированным основаниям без исполнения содержимого."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    list_parser = commands.add_parser("list", help="список и поиск по каталогу")
    list_parser.add_argument("--text", help="поиск в полях каталога")
    list_parser.add_argument(
        "--limit", type=_limit_integer, default=DEFAULT_LIMIT, help="число строк (1–100)"
    )
    show_parser = commands.add_parser("show", help="просмотр одного материала")
    show_parser.add_argument("number", help="номер материала из каталога, например 0040")
    show_parser.add_argument(
        "--row", type=_positive_integer, default=1, help="начальная строка/запись, нумерация с 1"
    )
    show_parser.add_argument(
        "--limit", type=_limit_integer, default=DEFAULT_LIMIT, help="число строк/записей (1–100)"
    )
    show_parser.add_argument("--text", help="поиск по строкам или значениям выбранного материала")
    show_parser.add_argument(
        "--offset",
        type=_offset_integer,
        default=0,
        help="смещение в символах внутри каждой строки/показанной CSV-записи",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.text is not None and not normalize_text(args.text):
        parser.error("--text не может быть пустым")
    try:
        rows = load_catalog()
        if args.command == "list":
            command_list(rows, args.text, args.limit)
        else:
            command_show(
                rows,
                args.number,
                start_row=args.row,
                limit=args.limit,
                query=args.text,
                offset=args.offset,
            )
    except (NavigatorError, OSError, EOFError, zlib.error) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
