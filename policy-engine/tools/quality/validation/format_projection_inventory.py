"""Inspect selected non-Python schema projections one file at a time.

This bounded selector recognizes the DatasetManifest 0.9 aliases and
RecordSession 1.0 fixture shape, their current forms, explicit migration
contracts, and selected computed JavaScript/TypeScript dispatch. JSON and TOML
use the standard library; YAML uses optional PyYAML. JavaScript/TypeScript and
SQL use targeted lexical selectors, not full language parsers.

The caller owns complete path and file-type enumeration, read receipts,
installed-package and entrypoint resolution, cross-file generated-copy
comparison, and Python AST/import/reflection analysis. An empty result means
only that this file-local selector found no listed signature. Computed
dispatch, oversized or unreadable files, unsupported YAML parsing, and
malformed structured input remain unresolved rather than being treated as
absence.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from typing import Literal

ProjectionStatus = Literal[
    "candidate",
    "legacy",
    "unresolved_by_construction",
    "migration_only",
    "historical",
]

_SUPPORTED_SUFFIXES = {
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".sql",
}
_MAX_FILE_BYTES = 8 * 1024 * 1024
_DATASET_OLD_FIELDS = frozenset({"datasetName", "rawHash"})
_DATASET_CURRENT_FIELDS = frozenset({"dataset_name", "raw_hash"})
_RECORD_BASE_FIELDS = frozenset(
    {
        "status_code",
        "headers",
        "body",
        "captured_at",
        "request_url",
        "request_method",
        "request_hash",
        "connector_id",
        "dataset_id",
    }
)
_RECORD_V2_FIELDS = frozenset({"request_body_kind", "request_body"})
_MIGRATION_DIRS = frozenset({"migration", "migrations", "migrate"})
_HISTORICAL_DIRS = frozenset(
    {
        "archive",
        "archives",
        "benchmarks",
        "docs",
        "examples",
        "fixtures",
        "historical",
        "snapshots",
        "test",
        "tests",
        "testdata",
        "test_data",
    }
)
_DATASET_CONTEXT = re.compile(r"dataset[\s_.-]*manifest", re.IGNORECASE)
_RECORD_CONTEXT = re.compile(r"record[\s_.-]*session", re.IGNORECASE)
_TEMPLATE = re.compile(r"(?:\x24\{[^}]+\}|\{\{[^}]+\}\})")
_JS_ALIAS_FIELD = re.compile(r"\b(?:datasetName|rawHash)\s*(?=:|,|})")
_JS_CURRENT_FIELD = re.compile(r"\b(?:dataset_name|raw_hash)\s*:")
_JS_RECORD_FIELD = re.compile(
    r"\b(?:status_code|headers|body|captured_at|request_url|request_method|"
    r"request_hash|connector_id|dataset_id)\s*:"
)
_JS_RECORD_V2_FIELD = re.compile(r"\brequest_body_kind\s*:|\brequest_body\s*:")
_JS_SCHEMA_START = re.compile(r"\b(?P<name>[$A-Za-z_][$\w]*)\s*=\s*z\s*\.\s*object\s*\(")
_JS_DYNAMIC = (
    re.compile(r"\bimport\s*\(\s*(?!['\"])[$A-Za-z_][$\w.]*"),
    re.compile(r"\brequire\s*\(\s*(?!['\"])[$A-Za-z_][$\w.]*"),
    re.compile(
        r"\b(?:schema|format|serializer|deserializer|decoder|reader|writer|migration)"
        r"[$\w]*\s*\[\s*[$A-Za-z_][$\w]*\s*\]"
    ),
    re.compile(r"\bReflect\s*\.\s*(?:get|apply)\s*\("),
)


def inspect_projection(path: str, raw: bytes) -> list[dict[str, object]]:
    """Inspect one selected official-format file for known projection signatures.

    Args:
        path: Normalized POSIX path relative to the product root.
        raw: Exact bytes supplied by the caller's measured read.

    Returns:
        JSON-serializable findings with kind, line, detail, and status. Unsupported
        suffixes are outside this selector and return an empty list. Findings do
        not establish cross-file reachability.

    """
    segments = _path_segments(path)
    if segments is None:
        return [
            _finding(
                "invalid_product_path",
                None,
                "Path is not a normalized product-relative POSIX path.",
                "unresolved_by_construction",
            )
        ]
    suffix = PurePosixPath(path).suffix.casefold()
    if suffix not in _SUPPORTED_SUFFIXES:
        return []
    if len(raw) > _MAX_FILE_BYTES:
        return [
            _finding(
                "input_size_limit",
                None,
                f"File exceeds this selector's {_MAX_FILE_BYTES}-byte text limit.",
                "unresolved_by_construction",
            )
        ]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [
            _finding(
                "text_decode_failure",
                raw[: exc.start].count(b"\n") + 1,
                "UTF-8 decoding failed; this file was not classified.",
                "unresolved_by_construction",
            )
        ]

    scope = _path_scope(segments)
    if suffix == ".json":
        return _inspect_json(path, text, scope)
    if suffix == ".toml":
        return _inspect_toml(path, text, scope)
    if suffix in {".yaml", ".yml"}:
        return _inspect_yaml(path, text, scope)
    if suffix == ".sql":
        return _inspect_sql(path, text, scope)
    return _inspect_js_ts(path, text, scope)


def _path_segments(path: str) -> tuple[str, ...] | None:
    if (
        not isinstance(path, str)
        or not path
        or path.startswith("/")
        or "\\" in path
        or re.match(r"^[A-Za-z]:", path)
        or any(part in {"", ".", ".."} for part in path.split("/"))
    ):
        return None
    return tuple(part.casefold() for part in path.split("/"))


def _path_scope(segments: tuple[str, ...]) -> ProjectionStatus | None:
    directories = segments[:-1]
    if any(part in _MIGRATION_DIRS or "migration" in part for part in directories):
        return "migration_only"
    if (
        any(part in _HISTORICAL_DIRS for part in directories)
        or segments[-1].endswith((".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx"))
        or segments[-1].startswith("test_")
    ):
        return "historical"
    return None


def _runtime_code_path(path: str) -> bool:
    return PurePosixPath(path).parts[0].casefold() in {"apps", "packages", "src"}


def _finding(
    kind: str,
    line: int | None,
    detail: str,
    status: ProjectionStatus,
) -> dict[str, object]:
    return {"kind": kind, "line": line, "detail": detail, "status": status}


def _scope_status(scope: ProjectionStatus | None) -> ProjectionStatus:
    return scope or "candidate"


def _line_of(text: str, needle: str) -> int | None:
    index = text.find(needle)
    return None if index < 0 else text.count("\n", 0, index) + 1


def _json_key_line(text: str, key: str) -> int | None:
    return _line_of(text, json.dumps(key, ensure_ascii=False))


def _context(parts: Sequence[str]) -> str:
    return " ".join(parts).casefold().replace("-", "_")


def _schema_version(
    node: Mapping[str, object],
    properties: Mapping[str, object] | None,
) -> str | None:
    value = node.get("schema_version", node.get("schemaVersion"))
    if isinstance(value, str):
        return value
    version_schema = (
        properties.get("schema_version", properties.get("schemaVersion"))
        if properties is not None
        else None
    )
    if isinstance(version_schema, Mapping):
        for key in ("const", "default"):
            candidate = version_schema.get(key)
            if isinstance(candidate, str):
                return candidate
        enum = version_schema.get("enum")
        if isinstance(enum, list) and len(enum) == 1 and isinstance(enum[0], str):
            return enum[0]
    return None


def _fields(node: Mapping[str, object]) -> tuple[set[str], Mapping[str, object] | None]:
    properties = node.get("properties")
    if isinstance(properties, Mapping):
        return {str(key) for key in properties}, properties
    return {str(key) for key in node}, None


def _inspect_json(
    path: str,
    text: str,
    scope: ProjectionStatus | None,
) -> list[dict[str, object]]:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        return [
            _finding(
                "json_parse_unresolved",
                exc.lineno,
                f"JSON parse failed at column {exc.colno}; structure was not selected.",
                "unresolved_by_construction",
            )
        ]
    return _inspect_tree(payload, text, path, scope)


def _inspect_tree(
    payload: object,
    text: str,
    path: str,
    scope: ProjectionStatus | None,
) -> list[dict[str, object]]:
    findings: list[dict[str, object]] = []
    seen: set[int] = set()

    def visit(node: object, context: tuple[str, ...]) -> None:
        if isinstance(node, Mapping):
            identity = id(node)
            if identity in seen:
                return
            seen.add(identity)
            keys = {str(key) for key in node}
            metadata = tuple(
                str(node[key])
                for key in (
                    "title",
                    "name",
                    "schema_name",
                    "schemaName",
                    "artifact",
                    "family",
                    "$ref",
                )
                if isinstance(node.get(key), (str, int))
            )
            local = (*context, *keys, *metadata)
            raw_properties = node.get("properties")
            properties = raw_properties if isinstance(raw_properties, Mapping) else None
            fields, _ = _fields(node)
            version = _schema_version(node, properties)
            joined = _context(local)

            if _DATASET_CONTEXT.search(joined):
                old = fields & _DATASET_OLD_FIELDS
                if old:
                    key = sorted(old)[0]
                    findings.append(
                        _finding(
                            "dataset_manifest_0_9_alias",
                            _json_key_line(text, key),
                            f"DatasetManifest context contains legacy field {key}; "
                            "this file alone does not prove runtime use.",
                            _scope_status(scope),
                        )
                    )
                if fields >= _DATASET_CURRENT_FIELDS and version in {None, "1.0"}:
                    findings.append(
                        _finding(
                            "dataset_manifest_current_1_0",
                            _json_key_line(text, "dataset_name"),
                            "DatasetManifest context carries the current snake_case fields.",
                            _scope_status(scope),
                        )
                    )

            if _RECORD_CONTEXT.search(joined):
                if version in {"1.0", "2.0"}:
                    findings.append(
                        _finding(
                            "record_session_v1" if version == "1.0" else "record_session_v2",
                            _json_key_line(text, "schema_version"),
                            f"RecordSession context declares schema version {version}.",
                            _scope_status(scope),
                        )
                    )
                if fields >= _RECORD_BASE_FIELDS:
                    current = fields >= _RECORD_V2_FIELDS
                    key = "request_body_kind" if current else "request_url"
                    findings.append(
                        _finding(
                            "record_session_v2_fixture" if current else "record_session_v1_fixture",
                            _json_key_line(text, key),
                            (
                                "RecordSession fixture shape includes both request-body identity fields."
                                if current
                                else "RecordSession fixture shape matches the older request-unbound fields."
                            ),
                            _scope_status(scope),
                        )
                    )

            for key, child in node.items():
                visit(child, (*local, str(key)))
        elif isinstance(node, list):
            for child in node:
                visit(child, context)

    visit(payload, tuple(PurePosixPath(path).parts))
    return _dedupe(findings)


def _has_pair(value: object, source: str, target: str) -> bool:
    if not isinstance(value, list):
        return False
    return any(
        isinstance(pair, list) and len(pair) == 2 and pair[0] == source and pair[1] == target
        for pair in value
    )


def _inspect_toml(
    path: str,
    text: str,
    scope: ProjectionStatus | None,
) -> list[dict[str, object]]:
    try:
        payload = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        line = getattr(exc, "lineno", None)
        return [
            _finding(
                "toml_parse_unresolved",
                line if isinstance(line, int) else None,
                "TOML parse failed; this file was not structurally classified.",
                "unresolved_by_construction",
            )
        ]
    findings = _inspect_tree(payload, text, path, scope)

    def visit(node: object) -> None:
        if isinstance(node, Mapping):
            artifact = node.get("artifact")
            pairs = node.get("version_pairs")
            if artifact == "dataset_manifest" and _has_pair(pairs, "0.9", "1.0"):
                findings.append(
                    _finding(
                        "dataset_manifest_registered_migration",
                        _line_of(text, 'artifact = "dataset_manifest"'),
                        "Configuration registers the Fabric-owned 0.9 to 1.0 conversion.",
                        "migration_only",
                    )
                )
            if artifact == "record_session" and _has_pair(pairs, "1.0", "2.0"):
                findings.append(
                    _finding(
                        "record_session_registered_migration",
                        _line_of(text, 'artifact = "record_session"'),
                        "Configuration registers the owner-specific 1.0 to 2.0 conversion.",
                        "migration_only",
                    )
                )
            for child in node.values():
                visit(child)
        elif isinstance(node, list):
            for child in node:
                visit(child)

    visit(payload)
    return _dedupe(findings)


def _inspect_yaml(
    path: str,
    text: str,
    scope: ProjectionStatus | None,
) -> list[dict[str, object]]:
    try:
        import yaml
    except ImportError:
        return [
            _finding(
                "yaml_parser_unavailable",
                None,
                "PyYAML is unavailable; this selector cannot establish YAML structure.",
                "unresolved_by_construction",
            )
        ]
    try:
        documents = list(yaml.safe_load_all(text))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = getattr(mark, "line", None)
        return [
            _finding(
                "yaml_parse_unresolved",
                line + 1 if isinstance(line, int) else None,
                "YAML parse failed; this file was not structurally classified.",
                "unresolved_by_construction",
            )
        ]
    if _TEMPLATE.search(text) and (_DATASET_CONTEXT.search(text) or _RECORD_CONTEXT.search(text)):
        line = _line_of(text, "$") or _line_of(text, "{{")
        return [
            _finding(
                "yaml_template_unresolved",
                line,
                "Template substitution can alter a selected format value before use.",
                "unresolved_by_construction",
            )
        ]
    return _dedupe(
        [row for document in documents for row in _inspect_tree(document, text, path, scope)]
    )


def _mask_js_comments_and_strings(text: str) -> str:
    chars = list(text)
    state = "code"
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        next_char = text[index + 1] if index + 1 < len(text) else ""
        if state == "code":
            if char == "/" and next_char == "/":
                chars[index] = chars[index + 1] = " "
                index += 2
                state = "line_comment"
                continue
            if char == "/" and next_char == "*":
                chars[index] = chars[index + 1] = " "
                index += 2
                state = "block_comment"
                continue
            if char in {"'", '"'} or ord(char) == 96:
                quote = char
                chars[index] = " "
                index += 1
                state = "string"
                continue
        elif state == "line_comment":
            if char == "\n":
                state = "code"
            else:
                chars[index] = " "
        elif state == "block_comment":
            if char == "*" and next_char == "/":
                chars[index] = chars[index + 1] = " "
                index += 2
                state = "code"
                continue
            if char != "\n":
                chars[index] = " "
        else:
            if char == "\\":
                chars[index] = " "
                if index + 1 < len(text) and text[index + 1] != "\n":
                    chars[index + 1] = " "
                    index += 2
                    continue
            elif char == quote:
                chars[index] = " "
                state = "code"
            elif char != "\n":
                chars[index] = " "
        index += 1
    return "".join(chars)


def _matching_brace(text: str, start: int) -> int | None:
    depth = 0
    for index in range(start, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return index
    return None


def _direct_zod_legacy_use(code: str, family: str) -> bool:
    for match in _JS_SCHEMA_START.finditer(code):
        opening = code.find("{", match.end())
        if opening < 0 or opening - match.end() > 2048:
            continue
        closing = _matching_brace(code, opening)
        if closing is None:
            continue
        body = code[opening : closing + 1]
        if family == "dataset_manifest":
            recognized = bool(_JS_ALIAS_FIELD.search(body))
        else:
            recognized = (
                all(re.search(rf"\b{re.escape(field)}\s*:", body) for field in _RECORD_BASE_FIELDS)
                and not set(re.findall(r"\b([A-Za-z_][\w]*)\s*:", body)) >= _RECORD_V2_FIELDS
            )
        if not recognized:
            continue
        name = re.escape(match.group("name"))
        if re.search(rf"\b{name}\s*\.\s*(?:parse|safeParse)\s*\(", code[closing + 1 :]):
            return True
    return False


def _inspect_js_ts(
    path: str,
    text: str,
    scope: ProjectionStatus | None,
) -> list[dict[str, object]]:
    code = _mask_js_comments_and_strings(text)
    findings: list[dict[str, object]] = []
    dataset_context = bool(_DATASET_CONTEXT.search(path)) or bool(_DATASET_CONTEXT.search(code))
    record_context = bool(_RECORD_CONTEXT.search(path)) or bool(_RECORD_CONTEXT.search(code))

    aliases = sorted({match.group(0).strip() for match in _JS_ALIAS_FIELD.finditer(code)})
    if dataset_context and aliases:
        status = _scope_status(scope)
        if (
            scope is None
            and _runtime_code_path(path)
            and _direct_zod_legacy_use(code, "dataset_manifest")
        ):
            status = "legacy"
        findings.append(
            _finding(
                "dataset_manifest_0_9_alias",
                _line_of(code, aliases[0]),
                (
                    "A statically consumed runtime schema declares a legacy DatasetManifest alias."
                    if status == "legacy"
                    else "DatasetManifest source contains a legacy camelCase field; "
                    "cross-file use is not established here."
                ),
                status,
            )
        )
    current_dataset = set(re.findall(r"\b(?:dataset_name|raw_hash)\s*:", code))
    if dataset_context and len(current_dataset) == 2:
        findings.append(
            _finding(
                "dataset_manifest_current_1_0",
                _line_of(code, "dataset_name"),
                "DatasetManifest source carries the current snake_case fields.",
                _scope_status(scope),
            )
        )

    record_fields = set(
        re.findall(
            r"\b(status_code|headers|body|captured_at|request_url|request_method|"
            r"request_hash|connector_id|dataset_id)\s*:",
            code,
        )
    )
    record_v2_fields = set(re.findall(r"\b(request_body_kind|request_body)\s*:", code))
    if record_context and record_fields >= _RECORD_BASE_FIELDS:
        current = record_v2_fields >= _RECORD_V2_FIELDS
        status = _scope_status(scope)
        if (
            not current
            and scope is None
            and _runtime_code_path(path)
            and _direct_zod_legacy_use(code, "record_session")
        ):
            status = "legacy"
        findings.append(
            _finding(
                "record_session_v2_fixture" if current else "record_session_v1_fixture",
                _line_of(code, "request_body_kind" if current else "request_url"),
                (
                    "A statically consumed runtime schema recognizes the request-unbound "
                    "RecordSession fixture shape."
                    if status == "legacy"
                    else (
                        "RecordSession source includes the request-bound v2 fixture fields."
                        if current
                        else "RecordSession source includes the older request-unbound fields; "
                        "cross-file use is not established here."
                    )
                ),
                status,
            )
        )

    if scope is None and _runtime_code_path(path):
        for pattern in _JS_DYNAMIC:
            match = pattern.search(code)
            if match is not None:
                findings.append(
                    _finding(
                        "computed_format_dispatch",
                        code.count("\n", 0, match.start()) + 1,
                        "A computed loader or registry selector cannot be resolved by this "
                        "file-only static selector.",
                        "unresolved_by_construction",
                    )
                )
                break
    if _TEMPLATE.search(text) and (_DATASET_CONTEXT.search(text) or _RECORD_CONTEXT.search(text)):
        line = _line_of(text, "$") or _line_of(text, "{{")
        findings.append(
            _finding(
                "format_template_unresolved",
                line,
                "Template substitution can alter a selected format name or version.",
                "unresolved_by_construction",
            )
        )
    return _dedupe(findings)


def _inspect_sql(
    path: str,
    text: str,
    scope: ProjectionStatus | None,
) -> list[dict[str, object]]:
    code = _mask_js_comments_and_strings(text)
    findings: list[dict[str, object]] = []
    dataset_context = bool(_DATASET_CONTEXT.search(code))
    aliases = sorted(set(re.findall(r"\b(datasetName|rawHash)\b", code)))
    if dataset_context and aliases:
        findings.append(
            _finding(
                "dataset_manifest_0_9_alias",
                _line_of(code, aliases[0]),
                "SQL declares or references a legacy DatasetManifest alias; execution is "
                "not established by this file selector.",
                _scope_status(scope),
            )
        )
    record_context = bool(_RECORD_CONTEXT.search(code))
    record_fields = set(
        re.findall(
            r"\b(status_code|headers|body|captured_at|request_url|request_method|"
            r"request_hash|connector_id|dataset_id|request_body_kind|request_body)\b",
            code,
        )
    )
    if record_context and record_fields >= _RECORD_BASE_FIELDS:
        current = record_fields >= _RECORD_V2_FIELDS
        findings.append(
            _finding(
                "record_session_v2_fixture" if current else "record_session_v1_fixture",
                _line_of(code, "request_body_kind" if current else "request_url"),
                "SQL contains a RecordSession field signature; execution and owner require "
                "caller-side resolution.",
                _scope_status(scope),
            )
        )
    if scope is None and re.search(r"\bexecute\s+(?:immediate|format)\b", code, re.I):
        if dataset_context or record_context:
            findings.append(
                _finding(
                    "computed_sql_format_dispatch",
                    _line_of(code, "execute"),
                    "Dynamic SQL constructs a format-sensitive statement that this selector "
                    "cannot resolve.",
                    "unresolved_by_construction",
                )
            )
    return _dedupe(findings)


def _dedupe(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    unique: dict[tuple[object, ...], dict[str, object]] = {}
    for row in rows:
        key = (row["kind"], row["line"], row["detail"], row["status"])
        unique[key] = row
    return sorted(
        unique.values(),
        key=lambda row: (
            row["line"] if isinstance(row["line"], int) else 0,
            str(row["kind"]),
            str(row["status"]),
            str(row["detail"]),
        ),
    )


__all__ = ["inspect_projection"]
