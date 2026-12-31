#!/usr/bin/env python3
"""Stream and summarize Paris participatory-budget implementation records.

The script reads the official CSV once, keeps only bounded aggregates in memory,
and writes a small JSON result beside itself. Raw records are never persisted.
"""

from __future__ import annotations

import codecs
import csv
import gzip
import hashlib
import io
import json
import re
import sys
import unicodedata
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterator


DATASET_URL = (
    "https://opendata.paris.fr/api/explore/v2.1/catalog/datasets/"
    "budget-participatif_operations-projets-gagnants-realisations/exports/csv?use_labels=true"
)
MAX_INPUT_BYTES = 25 * 1024 * 1024
CHUNK_BYTES = 64 * 1024


def normalize_header(value: str) -> str:
    """Fold a CSV header to its accent-insensitive comparison form."""
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    ascii_text = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(re.findall(r"[a-z0-9]+", ascii_text))


def parse_date(value: str) -> str | None:
    """Normalize a date to month precision, the source's displayed granularity."""
    clean = value.strip()
    if not clean:
        return None
    if re.fullmatch(r"\d{4}-\d{2}", clean):
        try:
            datetime.strptime(clean, "%Y-%m")
            return clean
        except ValueError:
            return None
    for candidate in (clean[:10], clean):
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(candidate, fmt).strftime("%Y-%m")
            except ValueError:
                pass
    return None


def parse_budget(value: str) -> Decimal | None:
    """Parse a budget cell into euros without assuming a locale for integers."""
    clean = value.strip().replace("\u202f", "").replace("\xa0", "").replace(" ", "")
    if not clean:
        return None
    clean = re.sub(r"[^0-9,.-]", "", clean)
    if not clean or clean in {"-", ".", ","}:
        return None
    if "," in clean and "." in clean:
        if clean.rfind(",") > clean.rfind("."):
            clean = clean.replace(".", "").replace(",", ".")
        else:
            clean = clean.replace(",", "")
    elif "," in clean:
        left, right = clean.rsplit(",", 1)
        clean = left + ("." + right if len(right) <= 2 else right)
    try:
        result = Decimal(clean)
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def select_field(headers: list[str], *aliases: str) -> int:
    """Select one CSV field by normalized label aliases."""
    normalized = [normalize_header(value) for value in headers]
    wanted = {normalize_header(value) for value in aliases}
    for index, value in enumerate(normalized):
        if value in wanted:
            return index
    for index, value in enumerate(normalized):
        if any(alias in value for alias in wanted):
            return index
    raise ValueError(f"CSV field missing for aliases: {aliases!r}; got {headers!r}")


def select_optional_field(headers: list[str], *aliases: str) -> int | None:
    """Select a field when present, otherwise mark it unavailable."""
    try:
        return select_field(headers, *aliases)
    except ValueError:
        return None


def stream_lines(response: Any, digest: Any, counter: list[int]) -> Iterator[str]:
    """Decode response chunks into CSV physical lines while hashing and bounding input."""
    decoder = codecs.getincrementaldecoder("utf-8-sig")()
    pending = ""
    while True:
        chunk = response.read(CHUNK_BYTES)
        if not chunk:
            tail = decoder.decode(b"", final=True)
            pending += tail
            if pending:
                yield pending
            return
        next_total = counter[0] + len(chunk)
        if next_total > MAX_INPUT_BYTES:
            raise ValueError(f"CSV input exceeds {MAX_INPUT_BYTES} byte cap")
        counter[0] = next_total
        digest.update(chunk)
        pending += decoder.decode(chunk)
        while "\n" in pending:
            line, pending = pending.split("\n", 1)
            yield line + "\n"
        if len(pending.encode("utf-8")) > 1024 * 1024:
            raise ValueError("CSV physical line exceeded the 1 MiB safety bound")


def cell(row: list[str], index: int) -> str:
    """Read a possibly short row cell as trimmed text."""
    return row[index].strip() if index < len(row) else ""


def add_set(mapping: dict[str, set[str]], key: str, value: str) -> None:
    """Add a nonempty value to a bounded set keyed by an entity ID."""
    if value:
        mapping[key].add(value)


def decimal_text(value: Decimal | None) -> str | None:
    """Render a decimal sum without exponent notation."""
    return format(value, "f") if value is not None else None


class BoundedResponse:
    """Hash and cap encoded HTTP entity bytes while preserving streaming reads."""

    def __init__(self, response: Any) -> None:
        self.response = response
        self.digest = hashlib.sha256()
        self.byte_count = 0

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = CHUNK_BYTES
        chunk = self.response.read(size)
        next_total = self.byte_count + len(chunk)
        if next_total > MAX_INPUT_BYTES:
            raise ValueError(f"encoded HTTP entity exceeds {MAX_INPUT_BYTES} byte cap")
        self.byte_count = next_total
        self.digest.update(chunk)
        return chunk


class PrefixReader:
    """Replay a small prefix before continuing with a bounded stream."""

    def __init__(self, prefix: bytes, source: Any) -> None:
        self.prefix = prefix
        self.source = source

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = CHUNK_BYTES
        if not self.prefix:
            return self.source.read(size)
        head = self.prefix[:size]
        self.prefix = self.prefix[len(head):]
        if len(head) == size:
            return head
        return head + self.source.read(size - len(head))


def main() -> int:
    request = urllib.request.Request(
        DATASET_URL,
        headers={"Accept": "text/csv", "User-Agent": "PolicyOS-public-data-research/1.0"},
    )
    retrieved_at = datetime.now(timezone.utc).isoformat()
    csv_digest = hashlib.sha256()
    byte_counter = [0]
    with urllib.request.urlopen(request, timeout=45) as response:
        content_length = response.headers.get("Content-Length")
        if content_length and int(content_length) > MAX_INPUT_BYTES:
            raise ValueError(f"HTTP Content-Length {content_length} exceeds 25 MiB cap")
        response_metadata = {
            "status": getattr(response, "status", None),
            "content_type": response.headers.get("Content-Type"),
            "content_length_header": content_length,
            "content_encoding": response.headers.get("Content-Encoding"),
            "last_modified": response.headers.get("Last-Modified"),
            "etag": response.headers.get("ETag"),
        }
        bounded_response = BoundedResponse(response)
        content_encoding = (response.headers.get("Content-Encoding") or "").casefold()
        prefix = bounded_response.read(2)
        prefixed_response = PrefixReader(prefix, bounded_response)
        is_gzip = "gzip" in content_encoding or prefix == b"\x1f\x8b"
        csv_body = gzip.GzipFile(fileobj=prefixed_response, mode="rb") if is_gzip else prefixed_response
        reader = csv.reader(stream_lines(csv_body, csv_digest, byte_counter), delimiter=";")
        headers = next(reader)
        field = {
            "action": select_optional_field(headers, "Action"),
            "operation_id": select_field(headers, "Identifiant de l’opération", "Identifiant de l'opération", "Identifiant opération", "Identifiant operation"),
            "project_id": select_field(headers, "Identifiant du projet lauréat", "Identifiant projet laureat"),
            "operation_status": select_field(headers, "Avancement de l’opération", "Avancement opération"),
            "project_status": select_field(headers, "Avancement du projet", "Avancement projet"),
            "budget": select_field(headers, "Budget global du projet lauréat", "Budget global projet laureat"),
            "project_url": select_field(headers, "Lien URL vers le projet lauréat", "Lien URL projet laureat"),
        }
        date_fields = {
            "operation_studies": select_field(headers, "Date de début des études de l’opération", "Date debut etudes operation"),
            "operation_procedures": select_field(headers, "Date de lancement des procédures de l’opération", "Date lancement procedures operation"),
            "operation_works": select_field(headers, "Date de lancement des travaux de l’opération", "Date lancement travaux operation"),
            "operation_forecast_delivery": select_field(headers, "Date prévisonnelle de livraison de l’opération", "Date prévisionnelle de livraison de l’opération", "Date previsionnelle livraison operation"),
            "operation_opening": select_field(headers, "Date d’ouverture de l’opération au public", "Date d'ouverture de l'operation au public"),
            "project_studies": select_field(headers, "Date de début des études du projet", "Date debut etudes projet"),
            "project_procedures": select_field(headers, "Date de lancement des procédures du projet", "Date lancement procedures projet"),
            "project_works": select_field(headers, "Date de lancement des travaux du projet", "Date lancement travaux projet"),
            "project_forecast_delivery": select_field(headers, "Date prévisonnelle de livraison du projet", "Date prévisionnelle de livraison du projet", "Date previsionnelle livraison projet"),
            "project_opening": select_field(headers, "Date d’ouverture du projet au public", "Date d'ouverture du projet au public"),
            "project_updated": select_field(headers, "Dernière mise à jour des données du projet", "Derniere mise a jour donnees projet"),
        }

        rows = 0
        action_counts: Counter[str] = Counter()
        operation_status_counts: Counter[str] = Counter()
        project_status_counts: Counter[str] = Counter()
        blank = Counter()
        project_rows: Counter[str] = Counter()
        project_operations: dict[str, set[str]] = defaultdict(set)
        project_statuses: dict[str, set[str]] = defaultdict(set)
        project_operation_statuses: dict[str, set[str]] = defaultdict(set)
        project_budgets: dict[str, set[str]] = defaultdict(set)
        project_dates: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        project_urls: dict[str, str] = {}
        operation_rows: Counter[str] = Counter()
        operation_projects: dict[str, set[str]] = defaultdict(set)
        operation_statuses: dict[str, set[str]] = defaultdict(set)
        operation_dates: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        row_budget_total = Decimal("0")
        row_budget_cells = 0
        date_missing = Counter()
        date_unparsed = Counter()
        chronology_violations = Counter()
        examples: dict[str, dict[str, Any]] = {}
        status_level_mismatch_rows = 0
        all_date_sets: dict[str, set[str]] = defaultdict(set)

        for raw_row in reader:
            if not raw_row or not any(value.strip() for value in raw_row):
                continue
            rows += 1
            action_index = field["action"]
            action = cell(raw_row, action_index) if action_index is not None else ""
            operation_id = cell(raw_row, field["operation_id"])
            project_id = cell(raw_row, field["project_id"])
            operation_status = cell(raw_row, field["operation_status"])
            project_status = cell(raw_row, field["project_status"])
            budget_raw = cell(raw_row, field["budget"])
            project_url = cell(raw_row, field["project_url"])
            if field["action"] is not None:
                if action:
                    action_counts[action] += 1
                else:
                    blank["action"] += 1
            if operation_status:
                operation_status_counts[operation_status] += 1
            else:
                blank["operation_status"] += 1
            if project_status:
                project_status_counts[project_status] += 1
                if project_id:
                    project_statuses[project_id].add(project_status)
            else:
                blank["project_status"] += 1
            if not operation_id:
                blank["operation_id"] += 1
            if not project_id:
                blank["project_id"] += 1
            if operation_id:
                operation_rows[operation_id] += 1
                if project_id:
                    operation_projects[operation_id].add(project_id)
                if operation_status:
                    operation_statuses[operation_id].add(operation_status)
            if project_id and operation_status:
                project_operation_statuses[project_id].add(operation_status)
            if operation_status and project_status and operation_status != project_status:
                status_level_mismatch_rows += 1
                if "status_level_mismatch" not in examples:
                    examples["status_level_mismatch"] = {
                        "project_id": project_id or None,
                        "operation_id": operation_id or None,
                        "project_url": project_url or None,
                        "operation_progress": operation_status,
                        "project_progress": project_status,
                        "interpretation": "Different scopes in the official schema; not by itself a contradiction.",
                    }
            if project_id:
                project_rows[project_id] += 1
                if operation_id:
                    project_operations[project_id].add(operation_id)
                if project_url and project_id not in project_urls:
                    project_urls[project_id] = project_url
            budget = parse_budget(budget_raw)
            if budget is not None:
                row_budget_total += budget
                row_budget_cells += 1
                if project_id:
                    project_budgets[project_id].add(decimal_text(budget) or "")

            parsed_dates: dict[str, str] = {}
            for name, index in date_fields.items():
                raw_date = cell(raw_row, index)
                if not raw_date:
                    date_missing[name] += 1
                    continue
                normalized_date = parse_date(raw_date)
                if not normalized_date:
                    date_unparsed[name] += 1
                    continue
                parsed_dates[name] = normalized_date
                all_date_sets[name].add(normalized_date)
                if project_id and name.startswith("project_"):
                    project_dates[project_id][name].add(normalized_date)
                if operation_id and name.startswith("operation_"):
                    operation_dates[operation_id][name].add(normalized_date)

            for left, right in (
                ("operation_studies", "operation_procedures"),
                ("operation_procedures", "operation_works"),
                ("project_studies", "project_procedures"),
                ("project_procedures", "project_works"),
            ):
                if left in parsed_dates and right in parsed_dates and parsed_dates[left] > parsed_dates[right]:
                    chronology_violations[f"{left}>{right}"] += 1
                    kind = "chronology_inversion"
                    if kind not in examples:
                        examples[kind] = {
                            "project_id": project_id or None,
                            "operation_id": operation_id or None,
                            "project_url": project_url or None,
                            "left_field": left,
                            "left_date": parsed_dates[left],
                            "right_field": right,
                            "right_date": parsed_dates[right],
                        }
            if project_id and len(project_statuses[project_id]) > 1 and "mixed_project_status" not in examples:
                examples["mixed_project_status"] = {
                    "project_id": project_id,
                    "operation_id": operation_id or None,
                    "project_url": project_url or project_urls.get(project_id) or None,
                    "project_status_values": sorted(project_statuses[project_id]),
                }
            if project_id and len(project_budgets[project_id]) > 1 and "mixed_project_budget" not in examples:
                examples["mixed_project_budget"] = {
                    "project_id": project_id,
                    "operation_id": operation_id or None,
                    "project_url": project_url or project_urls.get(project_id) or None,
                    "project_budget_values_eur": sorted(project_budgets[project_id]),
                }

        project_count = len(project_rows)
        operation_count = len(operation_rows)
        operation_row_counts = sorted(project_rows.values())
        project_ops_counts = sorted(len(values) for values in project_operations.values())
        mixed_project_statuses = {
            project_id: sorted(values)
            for project_id, values in project_statuses.items()
            if len(values) > 1
        }
        mixed_project_budgets = {
            project_id: values
            for project_id, values in project_budgets.items()
            if len(values) > 1
        }
        project_date_conflicts = {
            field_name: sum(1 for dates in by_field.values() if len(dates) > 1)
            for field_name, by_field in (
                (name, {pid: fields[name] for pid, fields in project_dates.items() if name in fields})
                for name in date_fields
                if name.startswith("project_")
            )
        }
        stable_project_budget_sum = Decimal("0")
        stable_project_budget_count = 0
        for values in project_budgets.values():
            if len(values) == 1:
                stable_project_budget_sum += Decimal(next(iter(values)))
                stable_project_budget_count += 1
        duplicate_operation_ids = sum(1 for count in operation_rows.values() if count > 1)
        multi_project_operation_ids = sum(1 for values in operation_projects.values() if len(values) > 1)
        repeated_project_budget_cells = row_budget_cells - stable_project_budget_count
        max_ops = max(project_ops_counts, default=0)
        median_ops = project_ops_counts[len(project_ops_counts) // 2] if project_ops_counts else None
        histogram = Counter(project_ops_counts)
        if max_ops:
            largest_project_id = min(
                project_id for project_id, ids in project_operations.items() if len(ids) == max_ops
            )
            largest_project_budget = next(iter(project_budgets.get(largest_project_id, set())), None)
            examples["largest_operation_group"] = {
                "project_id": largest_project_id,
                "unique_operation_count": max_ops,
                "project_budget_eur": largest_project_budget,
                "budget_cells_repeated_within_project_eur": (
                    decimal_text(Decimal(largest_project_budget) * max_ops)
                    if largest_project_budget is not None else None
                ),
                "project_url": project_urls.get(largest_project_id),
            }
        result = {
            "retrieved_at_utc": retrieved_at,
            "source": {
                "dataset_csv_url": DATASET_URL,
                "dataset_description_url": "https://opendata.paris.fr/explore/dataset/budget-participatif_operations-projets-gagnants-realisations/api/",
                "documentation_pdf_url": "https://opendata.paris.fr/api/datasets/1.0/budget-participatif_operations-projets-gagnants-realisations/attachments/description_jeu_de_donnees_operations_projets_gagnants_jusqua_realisation_2019_0417_pdf",
                "license": "ODbL (per official dataset listing)",
                "http": response_metadata,
                "input_csv_bytes": byte_counter[0],
                "input_http_entity_bytes": bounded_response.byte_count,
                "csv_sha256": csv_digest.hexdigest(),
                "http_entity_sha256": bounded_response.digest.hexdigest(),
                "raw_dataset_written": False,
            },
            "schema": headers,
            "denominator": {
                "nonempty_csv_rows": rows,
                "unique_nonblank_project_ids": project_count,
                "unique_nonblank_operation_ids": operation_count,
                "rows_without_project_id": blank["project_id"],
                "rows_without_operation_id": blank["operation_id"],
                "duplicate_operation_ids": duplicate_operation_ids,
                "operation_ids_attached_to_multiple_projects": multi_project_operation_ids,
                "projects_with_rows": project_count,
                "project_operation_counts": {
                    "min": min(project_ops_counts, default=None),
                    "median_upper": median_ops,
                    "max": max_ops,
                    "histogram": {str(key): histogram[key] for key in sorted(histogram)},
                },
                "rows_per_project": {
                    "min": min(operation_row_counts, default=None),
                    "median_upper": operation_row_counts[len(operation_row_counts) // 2] if operation_row_counts else None,
                    "max": max(operation_row_counts, default=0),
                },
            },
            "status_counts": {
                "action": dict(sorted(action_counts.items())) if field["action"] is not None else None,
                "action_field_present": field["action"] is not None,
                "operation_progress": dict(sorted(operation_status_counts.items())),
                "project_progress": dict(sorted(project_status_counts.items())),
                "blank_cells": dict(sorted(blank.items())),
                "projects_with_multiple_project_progress_values": len(mixed_project_statuses),
                "projects_with_multiple_project_progress_values_ids": sorted(mixed_project_statuses)[:20],
                "projects_with_multiple_operation_progress_values": sum(1 for values in project_operation_statuses.values() if len(values) > 1),
                "rows_where_operation_and_project_progress_values_differ": status_level_mismatch_rows,
                "operation_ids_with_multiple_progress_values": sum(1 for values in operation_statuses.values() if len(values) > 1),
            },
            "budget_accounting": {
                "parsed_project_budget_cells": row_budget_cells,
                "unique_projects_with_one_stable_project_budget": stable_project_budget_count,
                "projects_with_conflicting_project_budget_values": len(mixed_project_budgets),
                "project_budget_cell_sum_eur_repeated_by_operation_rows": decimal_text(row_budget_total),
                "stable_one_per_project_budget_sum_eur": decimal_text(stable_project_budget_sum),
                "row_cell_sum_divided_by_stable_unique_sum": (
                    str((row_budget_total / stable_project_budget_sum).quantize(Decimal("0.0001")))
                    if stable_project_budget_sum else None
                ),
                "interpretation": "The source field is project-global. Summing it per operation row repeats the project budget; stable unique-project sum excludes projects with inconsistent budget values.",
            },
            "date_quality": {
                "comparison_precision": "month (YYYY-MM), matching observed source format",
                "missing_cells_by_field": dict(sorted(date_missing.items())),
                "unparsed_nonblank_cells_by_field": dict(sorted(date_unparsed.items())),
                "observed_date_min_max_by_field": {
                    name: {"min": min(values), "max": max(values), "distinct": len(values)}
                    for name, values in sorted(all_date_sets.items())
                },
                "actual_stage_chronology_inversions": dict(sorted(chronology_violations.items())),
                "projects_with_conflicting_project_level_date_values_by_field": dict(sorted(project_date_conflicts.items())),
            },
            "counterexample_candidates": examples,
            "source_assurance": {
                "official_description_says_data_are_from_city_services": True,
                "independent_verifier_field_present": False,
                "missing_project_update_date_rows": date_missing.get("project_updated", 0),
                "interpretation": "City-service reporting and a last-update date are provenance cues, not independent confirmation that an operation was delivered.",
            },
            "limitations": [
                "The dataset covers winning projects and their operations; it is not a complete submitted-proposal or rejected-proposal census.",
                "A row is an operation, while project IDs repeat across operations; project-global budgets must not be summed per row.",
                "Different operation progress states within a project can be legitimate; project-level state disagreement needs source-level review and may reflect non-atomic updates.",
                "Forecast delivery dates and public-opening dates have different time roles and are not treated as a simple chronological pair.",
                "The dataset is reported by municipal services; this analysis has no independent field-level verification of implementation.",
            ],
        }

    out_path = Path(__file__).with_name("results.json")
    with out_path.open("w", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2, sort_keys=True)
        stream.write("\n")
    print(json.dumps({"results_path": str(out_path), "rows": rows, "csv_bytes": byte_counter[0], "http_entity_bytes": bounded_response.byte_count, "csv_sha256": csv_digest.hexdigest()}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"analysis failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise
