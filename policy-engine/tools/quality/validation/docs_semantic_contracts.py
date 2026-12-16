"""Generate and verify bounded API and migration contract documentation blocks."""

from __future__ import annotations

import ast
import hashlib
import importlib
import json
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tools.lib.fs import measured_is_file, measured_read_text

HUMAN_GATE_ROUTE = "/api/v1/runs/{run_id}/human-decision-gate"
HUMAN_GATE_COMPONENT = "HumanDecisionGateResponse"
HUMAN_GATE_BLOCK = "human-decision-gate-schema"
HUMAN_GATE_MIGRATION_BLOCK = "human-decision-gate-client-migration"
MIGRATION_BLOCK = "migration-receipt-lifecycle"

OPENAPI = Path("schemas/runtime_api_v1.openapi.json")
GATE_MODEL = Path("src/polisyos/runtime/http/services/human_decision_contracts.py")
GATE_ROUTE = Path("src/polisyos/runtime/http/routes/human_decisions.py")
MIGRATION_MODEL = Path("src/polisyos/core/contracts/migration.py")
MIGRATION_WRITER = Path("src/polisyos/runtime/persistence/migration.py")
RECORD_CONVERTER = Path("src/polisyos/fabric/data_plane/record_session_migration.py")
REPLAY_STORE = Path("src/polisyos/fabric/data_plane/replay_store.py")
MIGRATION_TOML = Path("ops/migrations/migration-contracts.toml")

RUNS_PAGE = Path("docs/reference/api/runs.md")
GUIDE_PAGE = Path("docs/reference/api/migration-guide.md")
RUNBOOK_PAGE = Path("docs/runbooks/migration-release-promotion.md")
TARGET_PAGES = (RUNS_PAGE, GUIDE_PAGE, RUNBOOK_PAGE)
SOURCE_PATHS = (
    OPENAPI,
    GATE_MODEL,
    GATE_ROUTE,
    MIGRATION_MODEL,
    Path("src/polisyos/core/contracts/owned_attempt_anchor.py"),
    Path("src/polisyos/core/artifacts/manifest.py"),
    Path("src/polisyos/core/artifacts/ids.py"),
    MIGRATION_WRITER,
    RECORD_CONVERTER,
    REPLAY_STORE,
    MIGRATION_TOML,
)
PROBES = (*TARGET_PAGES, *SOURCE_PATHS)
ANCHORS = {
    RUNS_PAGE: (
        "## `GET /api/v1/runs/{run_id}/candidate-acquisition-experiment`",
        True,
    ),
    GUIDE_PAGE: ("## Rollout Checklist", True),
    RUNBOOK_PAGE: ("## Symptom", True),
}
REQUIRED_ROLES = {
    "contract",
    "purpose",
    "audience",
    "tenant",
    "provenance",
    "resolution_time",
    "decision_status",
    "authority",
}


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)


def _digest(value: Any) -> str:
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def _marker(block_id: str, side: str) -> str:
    return f"<!-- {side} POLICYOS GENERATED: {block_id} -->"


def _refs(value: Any) -> tuple[str, ...]:
    found: list[str] = []
    if isinstance(value, Mapping):
        if isinstance(value.get("$ref"), str):
            found.append(value["$ref"])
        for child in value.values():
            found.extend(_refs(child))
    elif isinstance(value, list):
        for child in value:
            found.extend(_refs(child))
    return tuple(found)


def openapi_contract(document: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    path_item = document.get("paths", {}).get(HUMAN_GATE_ROUTE)
    operation = path_item.get("get") if isinstance(path_item, Mapping) else None
    responses = operation.get("responses") if isinstance(operation, Mapping) else None
    response = responses.get("200") if isinstance(responses, Mapping) else None
    content = response.get("content") if isinstance(response, Mapping) else None
    media = content.get("application/json") if isinstance(content, Mapping) else None
    body = media.get("schema") if isinstance(media, Mapping) else None
    ref = f"#/components/schemas/{HUMAN_GATE_COMPONENT}"
    if not isinstance(body, Mapping) or body.get("$ref") != ref:
        raise ValueError(f"OpenAPI GET {HUMAN_GATE_ROUTE} does not return {ref}")
    schemas = document.get("components", {}).get("schemas")
    if not isinstance(schemas, Mapping) or not isinstance(
        schemas.get(HUMAN_GATE_COMPONENT), Mapping
    ):
        raise ValueError(f"OpenAPI component is missing: {HUMAN_GATE_COMPONENT}")
    root_schema = schemas[HUMAN_GATE_COMPONENT]
    closure: dict[str, Any] = {}
    pending = list(_refs(root_schema))
    while pending:
        reference = pending.pop()
        prefix = "#/components/schemas/"
        if not reference.startswith(prefix):
            raise ValueError(f"unsupported OpenAPI schema reference: {reference}")
        name = reference[len(prefix) :].replace("~1", "/").replace("~0", "~")
        if name == HUMAN_GATE_COMPONENT or name in closure:
            continue
        component = schemas.get(name)
        if not isinstance(component, Mapping):
            raise ValueError(f"OpenAPI component reference does not resolve: {reference}")
        closure[name] = component
        pending.extend(_refs(component))
    metadata = root_schema.get("x-policyos")
    properties = root_schema.get("properties")
    if not isinstance(metadata, Mapping) or not isinstance(properties, Mapping):
        raise ValueError("HumanDecisionGateResponse role metadata/properties are missing")
    if not REQUIRED_ROLES.issubset(metadata):
        raise ValueError("HumanDecisionGateResponse is missing x-policyos role metadata")
    property_roles = {
        "tenant",
        "provenance",
        "resolution_time",
        "decision_status",
        "authority",
    }
    for role in property_roles:
        selected = metadata[role] if isinstance(metadata[role], list) else [metadata[role]]
        if not selected or any(
            not isinstance(name, str) or name not in properties for name in selected
        ):
            raise ValueError(f"HumanDecisionGateResponse role {role} selects no property")
    authority = properties[metadata["authority"]]
    if not isinstance(authority, Mapping) or authority.get("const") is not False:
        raise ValueError("HumanDecisionGateResponse authority must remain literal false")
    payload = {
        "route": {
            "method": "GET",
            "path": HUMAN_GATE_ROUTE,
            "response_status": "200",
            "media_type": "application/json",
            "component": HUMAN_GATE_COMPONENT,
        },
        "schema": root_schema,
        "referenced_components": dict(sorted(closure.items())),
    }
    return payload, dict(metadata)


def _resolve(schema: Mapping[str, Any], reference: str) -> Any:
    if not reference.startswith("#/"):
        raise ValueError(f"unsupported JSON Schema reference: {reference}")
    value: Any = schema
    for encoded in reference[2:].split("/"):
        part = encoded.replace("~1", "/").replace("~0", "~")
        if not isinstance(value, Mapping) or part not in value:
            raise ValueError(f"JSON Schema reference does not resolve: {reference}")
        value = value[part]
    return value


def _enum(
    value: Any, schema: Mapping[str, Any], seen: frozenset[str] = frozenset()
) -> tuple[Any, ...]:
    if not isinstance(value, Mapping):
        return ()
    ref = value.get("$ref")
    if isinstance(ref, str):
        if ref in seen:
            return ()
        return _enum(_resolve(schema, ref), schema, seen | {ref})
    if isinstance(value.get("enum"), list):
        return tuple(value["enum"])
    if "const" in value:
        return (value["const"],)
    values: list[Any] = []
    for key in ("anyOf", "oneOf", "allOf"):
        options = value.get(key)
        if isinstance(options, list):
            for option in options:
                values.extend(_enum(option, schema, seen))
    return tuple(dict.fromkeys(values))


def _property_enum(
    value: Any, property_name: str, schema: Mapping[str, Any], seen: frozenset[str] = frozenset()
) -> tuple[Any, ...]:
    if not isinstance(value, Mapping):
        return ()
    ref = value.get("$ref")
    if isinstance(ref, str):
        if ref in seen:
            return ()
        return _property_enum(_resolve(schema, ref), property_name, schema, seen | {ref})
    props = value.get("properties")
    if isinstance(props, Mapping) and property_name in props:
        return _enum(props[property_name], schema)
    values: list[Any] = []
    for key in ("anyOf", "oneOf", "allOf"):
        options = value.get(key)
        if isinstance(options, list):
            for option in options:
                values.extend(_property_enum(option, property_name, schema, seen))
    return tuple(dict.fromkeys(values))


def _model_schema(repo_root: Path, expected_hash: str) -> tuple[Any, dict[str, Any]]:
    source = (repo_root / MIGRATION_MODEL).resolve()
    source_root = (repo_root / "src").resolve()
    if not source.is_relative_to(source_root):
        raise ValueError("MigrationReceipt source is outside selected src/")
    if str(source_root) not in sys.path:
        sys.path.insert(0, str(source_root))
    module = importlib.import_module("polisyos.core.contracts.migration")
    if Path(module.__file__).resolve() != source:
        raise ValueError("MigrationReceipt import did not resolve to the selected source")
    if sha256(measured_read_text(source)) != expected_hash:
        raise ValueError("MigrationReceipt source changed during schema rendering")
    model = getattr(module, "MigrationReceipt", None)
    if model is None or model.__module__ != module.__name__:
        raise ValueError("canonical MigrationReceipt model is unavailable")
    schema = model.model_json_schema(mode="validation")
    if not isinstance(schema, dict):
        raise ValueError("MigrationReceipt did not produce a JSON Schema object")
    return module, schema


def _rule_data(repo_root: Path, expected_source_sha256: str) -> dict[str, Any]:
    source_root = (repo_root / "src").resolve()
    writer_path = (repo_root / MIGRATION_WRITER).resolve()
    if not writer_path.is_relative_to(source_root):
        raise ValueError("migration rule owner is outside selected src/")
    if str(source_root) not in sys.path:
        sys.path.insert(0, str(source_root))
    module = importlib.import_module("polisyos.runtime.persistence.migration")
    if Path(module.__file__).resolve() != writer_path:
        raise ValueError("migration rule import did not resolve to the selected owner")
    if sha256(measured_read_text(writer_path)) != expected_source_sha256:
        raise ValueError("migration rule owner changed while its rule was being resolved")
    rule = getattr(module, "RECORD_SESSION_RULE", None)
    if rule is None or not callable(getattr(rule, "model_dump", None)):
        raise ValueError("canonical record-session MigrationRule is unavailable")
    data = rule.model_dump(mode="json")
    required = {
        "family",
        "owner",
        "converter",
        "version",
        "source_version",
        "target_version",
    }
    if not isinstance(data, Mapping) or not required.issubset(data):
        raise ValueError("record-session MigrationRule is missing version identity fields")
    if any(not isinstance(data[key], str) or not data[key] for key in required):
        raise ValueError("record-session MigrationRule identity fields must be non-empty strings")
    return {key: data[key] for key in sorted(required)}


def _docstring(source: str, name: str) -> str:
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            doc = ast.get_docstring(node, clean=True)
            if doc:
                return doc
    raise ValueError(f"migration lifecycle owner is missing {name} docstring")


def _cell(value: Any) -> str:
    if isinstance(value, (list, dict, tuple)):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return str(value).replace("|", "&#124;").replace("\n", "<br>")


def _schema_details(label: str, value: dict[str, Any]) -> str:
    """Keep a complete machine-readable schema available below the short field guide."""
    code = "```json\n" + canonical_json(value) + "\n```"
    return f'??? example "{label}"\n\n' + "\n".join("    " + line for line in code.splitlines())


def _table(headers: tuple[str, ...], rows: list[tuple[Any, ...]]) -> str:
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    lines.extend("| " + " | ".join(_cell(value) for value in row) + " |" for row in rows)
    return "\n".join(lines)


def _source_data(repo_root: Path) -> tuple[dict[Path, str], list[dict[str, str]]]:
    contents = {path: measured_read_text(repo_root / path) for path in SOURCE_PATHS}
    manifest = [
        {"path": path.as_posix(), "sha256": sha256(contents[path])} for path in SOURCE_PATHS
    ]
    return contents, manifest


def build_generated_contract_blocks(repo_root: Path) -> tuple[dict[Path, str], dict[str, Any]]:
    contents, manifest = _source_data(repo_root)
    openapi = json.loads(contents[OPENAPI])
    if not isinstance(openapi, Mapping):
        raise ValueError("Runtime OpenAPI document is not an object")
    human, roles = openapi_contract(openapi)
    closure_hash = _digest(human)
    openapi_hash = sha256(contents[OPENAPI])
    status_field = roles["decision_status"]
    status_values = _enum(human["schema"]["properties"][status_field], openapi)
    if not status_values:
        raise ValueError("human-decision status enum is not present in OpenAPI")
    authority_field = roles["authority"]
    authority_value = human["schema"]["properties"][authority_field]["const"]
    summary = _table(
        ("Response property", "Value"),
        [
            ("Contract", roles["contract"]),
            ("Purpose", roles["purpose"]),
            ("Audience", roles["audience"]),
            ("Tenant field", roles["tenant"]),
            (f"Values of `{status_field}`", status_values),
            ("Provenance fields", roles["provenance"]),
            ("Resolution time field", roles["resolution_time"]),
            (f"Fixed value of `{authority_field}`", json.dumps(authority_value)),
        ],
    )
    human_block = "\n".join(
        (
            _marker(HUMAN_GATE_BLOCK, "BEGIN"),
            "### Human-decision gate response contract",
            "",
            "This is a reviewer projection. The committed Runtime OpenAPI snapshot defines the response and every schema it references.",
            "",
            summary,
            "",
            f"- OpenAPI snapshot SHA-256 `{openapi_hash}`.",
            f"- Response and referenced components SHA-256 `{closure_hash}`.",
            f"- Owning model SHA-256 `{sha256(contents[GATE_MODEL])}`. Route owner SHA-256 `{sha256(contents[GATE_ROUTE])}`.",
            "",
            "Regenerate these blocks with `uv run --offline python -m tools.quality.validation.check_docs_accuracy --write-contract-docs --repo-root .`.",
            "",
            _schema_details("OpenAPI response and referenced components", human),
            _marker(HUMAN_GATE_BLOCK, "END"),
        )
    )

    model_hash = sha256(contents[MIGRATION_MODEL])
    migration_module, receipt_schema = _model_schema(repo_root, model_hash)
    receipt_statuses_schema = receipt_schema["properties"]["source_statuses"]["items"]
    if "$ref" in receipt_statuses_schema:
        receipt_statuses_schema = _resolve(receipt_schema, receipt_statuses_schema["$ref"])
    status_values_receipt = _enum(receipt_statuses_schema["properties"]["status"], receipt_schema)
    outcome_values = _property_enum(
        receipt_schema["properties"]["result"], "outcome", receipt_schema
    )
    use_schema = receipt_schema["properties"]["may_not_use_for"]
    use_items = use_schema.get("items", use_schema.get("prefixItems"))
    if isinstance(use_items, list):
        use_values = tuple(
            dict.fromkeys(value for item in use_items for value in _enum(item, receipt_schema))
        )
    elif isinstance(use_items, Mapping):
        use_values = _enum(use_items, receipt_schema)
    else:
        use_values = ()
    if not status_values_receipt or not outcome_values or not use_values:
        raise ValueError("MigrationReceipt status/outcome/use-limit schema is incomplete")
    receipt_kind = getattr(migration_module, "MIGRATION_RECEIPT_KIND", None)
    receipt_schema_name = getattr(migration_module, "MIGRATION_RECEIPT_SCHEMA", None)
    if not isinstance(receipt_kind, str) or not isinstance(receipt_schema_name, str):
        raise ValueError("migration receipt kind/schema identity is missing")

    writer = contents[MIGRATION_WRITER]
    rule = _rule_data(repo_root, sha256(writer))
    lifecycle = {
        name: _docstring(writer, name)
        for name in ("migrate_record_session", "read_migration_history", "verify_migration")
    }
    toml = tomllib.loads(contents[MIGRATION_TOML])
    root_contract = toml.get("migration_contracts")
    classes = toml.get("migration_class")
    bindings = toml.get("helper_binding")
    if (
        not isinstance(root_contract, Mapping)
        or not isinstance(classes, list)
        or not isinstance(bindings, list)
    ):
        raise ValueError("migration-contracts.toml class/binding tables are unavailable")
    class_rows = [
        (
            row.get("id", ""),
            row.get("owner", ""),
            row.get("runtime_policy", ""),
            row.get("draft_policy", ""),
            row.get("legacy_policy", ""),
            row.get("release_gate", ""),
            row.get("operator_docs", []),
        )
        for row in classes
        if isinstance(row, Mapping)
    ]
    binding_rows = [
        (
            row.get("artifact", ""),
            row.get("owner", ""),
            row.get("route_kind", ""),
            row.get("version_pairs", "not declared"),
            row.get("migration_class", ""),
            row.get("cli", "not declared"),
        )
        for row in bindings
        if isinstance(row, Mapping)
    ]
    class_table = _table(
        ("Class", "Owner", "Runtime", "Draft", "Legacy", "Release gate", "Operator docs"),
        class_rows,
    )
    binding_table = _table(
        ("Artifact", "Owner", "Route", "Version pairs", "Class", "CLI"),
        binding_rows,
    )
    matching = [
        row
        for row in bindings
        if isinstance(row, Mapping) and row.get("artifact") == rule["family"]
    ]
    binding_note = (
        f"Matching helper binding(s): `{_cell(matching)}`."
        if matching
        else (
            f"No helper_binding row names family `{rule['family']}` in this TOML snapshot. "
            "Use the direct persistence API for this rule."
        )
    )
    required_evidence = root_contract.get("required_promotion_evidence", [])
    if not isinstance(required_evidence, list):
        raise ValueError("migration-contracts required promotion evidence is not a list")
    lifecycle_text = "\n\n".join(f"**`{name}`**\n\n{doc}" for name, doc in lifecycle.items())
    receipt_schema_hash = _digest(receipt_schema)
    writer_hash = sha256(contents[MIGRATION_WRITER])
    writer_ast_hash = sha256(ast.dump(ast.parse(writer), include_attributes=False))
    toml_hash = sha256(contents[MIGRATION_TOML])
    source_table = _table(
        ("Owner input", "SHA-256"),
        [(item["path"], item["sha256"]) for item in manifest],
    )
    receipt_block = "\n".join(
        (
            _marker(MIGRATION_BLOCK, "BEGIN"),
            "## Current migration contract and receipt",
            "",
            "This generated section binds the published guidance to the current migration model, persistence path, converter, replay store, and migration contract. A changed source fingerprint makes this section stale until regenerated and reviewed.",
            "",
            "### Registered migration classes",
            "",
            class_table,
            "",
            f"Required promotion evidence in `{MIGRATION_TOML.as_posix()}`: `{_cell(required_evidence)}`.",
            "",
            "### Helper bindings in the current contract",
            "",
            binding_table,
            "",
            "### Selected local record-session rule and lifecycle",
            "",
            _table(("Rule property", "Value"), list(rule.items())),
            "",
            binding_note,
            "",
            f"The `{receipt_schema_name}` receipt records an offline conversion. Only the owner may authorize use of the migrated material.",
            "",
            _table(
                ("Receipt field", "Value"),
                [
                    ("Artifact kind", receipt_kind),
                    ("Outcome", outcome_values),
                    ("Source statuses", status_values_receipt),
                    ("Prohibited uses", use_values),
                ],
            ),
            "",
            lifecycle_text,
            "",
            "### Receipt schema",
            "",
            f"Schema SHA-256 `{receipt_schema_hash}`. Model owner SHA-256 `{model_hash}`. Persistence source and syntax tree SHA-256 `{writer_hash}` / `{writer_ast_hash}`. Migration contract SHA-256 `{toml_hash}`.",
            "",
            _schema_details("Complete receipt schema", receipt_schema),
            "",
            "### Selected input fingerprints",
            "",
            source_table,
            "",
            "Regenerate only these contract blocks with `uv run --offline python -m tools.quality.validation.check_docs_accuracy --write-contract-docs --repo-root .`. Migration execution and approval are separate operations.",
            _marker(MIGRATION_BLOCK, "END"),
        )
    )

    client_block = "\n".join(
        (
            _marker(HUMAN_GATE_MIGRATION_BLOCK, "BEGIN"),
            "## Human-decision gate response compatibility",
            "",
            f"Clients reading `{roles['contract']}` must handle each response status and retain the tenant, provenance and resolution time.",
            "",
            summary,
            "",
            "Reading the gate gives the reviewer a record of the decision. Submitting a decision requires a separate protected operation. Regenerate strict API clients when the response or a referenced component changes.",
            "",
            f"See the [Runs API reference](runs.md#human-decision-gate-response-contract) for the complete schema. The OpenAPI snapshot has SHA-256 `{openapi_hash}`. The response and its referenced components have SHA-256 `{closure_hash}`.",
            _marker(HUMAN_GATE_MIGRATION_BLOCK, "END"),
        )
    )
    blocks = {RUNS_PAGE: human_block, GUIDE_PAGE: client_block, RUNBOOK_PAGE: receipt_block}
    receipt = {
        "selected": True,
        "selector": "fixed HumanDecisionGateResponse OpenAPI closure and migration receipt/lifecycle owner set",
        "route": human["route"],
        "response_closure_sha256": closure_hash,
        "receipt_schema_sha256": receipt_schema_hash,
        "record_session_rule": rule,
        "migration_contract_classes": len(class_rows),
        "migration_helper_bindings": len(binding_rows),
        "source_manifest": manifest,
        "target_pages": [page.as_posix() for page in TARGET_PAGES],
        "unresolved_by_construction": [
            "The receipt schema includes selected references, manifests and artifact IDs. Other transitive Python imports fall outside the explicit file list.",
            "Model validators are not encoded by JSON Schema; their current implementation is SHA-256 bound to the published block.",
            "The content gate is limited to the named response closure and migration lifecycle owner set; other prose and runtime behavior remain unmeasured.",
            "Generated documentation does not execute or authorize a migration.",
        ],
    }
    return blocks, receipt


def block_mismatch(page_text: str, block_id: str, expected: str) -> tuple[int, str] | None:
    begin = _marker(block_id, "BEGIN")
    end = _marker(block_id, "END")
    if page_text.count(begin) != 1 or page_text.count(end) != 1:
        return 1, f"generated contract block `{block_id}` is missing or ambiguous"
    start = page_text.index(begin)
    finish = page_text.index(end, start)
    actual = page_text[start : finish + len(end)]
    if actual != expected.rstrip("\n"):
        return page_text[:start].count("\n") + 1, (
            f"generated contract block `{block_id}` is stale; regenerate with "
            "check_docs_accuracy.py --write-contract-docs"
        )
    return None


def _replace_block(page_text: str, block_id: str, expected: str, anchor: str, before: bool) -> str:
    begin = _marker(block_id, "BEGIN")
    end = _marker(block_id, "END")
    begins, ends = page_text.count(begin), page_text.count(end)
    if begins == 1 and ends == 1:
        start = page_text.index(begin)
        finish = page_text.index(end, start) + len(end)
        if page_text.index(end) < start:
            raise ValueError(f"generated block markers are reversed: `{block_id}`")
        return page_text[:start] + expected + page_text[finish:]
    if begins or ends:
        raise ValueError(f"generated block markers are partial or duplicated: `{block_id}`")
    if page_text.count(anchor) != 1:
        raise ValueError(f"cannot insert block {block_id}: insertion anchor is missing/ambiguous")
    offset = page_text.index(anchor)
    position = offset if before else offset + len(anchor)
    return (
        page_text[:position].rstrip("\n")
        + "\n\n"
        + expected
        + "\n\n"
        + page_text[position:].lstrip("\n")
    )


def _block_id(page: Path) -> str:
    return {
        RUNS_PAGE: HUMAN_GATE_BLOCK,
        GUIDE_PAGE: HUMAN_GATE_MIGRATION_BLOCK,
        RUNBOOK_PAGE: MIGRATION_BLOCK,
    }[page]


def _selected(repo_root: Path) -> tuple[bool, list[dict[str, Any]]]:
    probes = [
        {"path": path.as_posix(), "exists": measured_is_file(repo_root / path)} for path in PROBES
    ]
    return any(item["exists"] for item in probes), probes


def check_generated_contract_docs(
    repo_root: Path, published_files: set[Path]
) -> tuple[dict[str, Any], list[tuple[Path, int, str]]]:
    """Check selected generated blocks using actual MkDocs publication membership."""
    selected, probes = _selected(repo_root)
    if not selected:
        return (
            {
                "selected": False,
                "selector": "no named contract source or target page exists",
                "scope_probes": probes,
                "unresolved_by_construction": [
                    "Contract documentation check was not selected for this minimal repository root."
                ],
            },
            [],
        )
    blocks, receipt = build_generated_contract_blocks(repo_root)
    receipt["scope_probes"] = probes
    published = {path.resolve() for path in published_files}
    findings: list[tuple[Path, int, str]] = []
    for page, block in blocks.items():
        path = repo_root / page
        if path.resolve() not in published:
            findings.append(
                (
                    repo_root / "mkdocs.yml",
                    1,
                    f"required page {page.as_posix()} is not published by MkDocs",
                )
            )
            continue
        issue = block_mismatch(measured_read_text(path), _block_id(page), block)
        if issue:
            findings.append((path, issue[0], issue[1]))
    return receipt, findings


def _safe_write(path: Path) -> None:
    if path.is_symlink() or path.resolve() != path.absolute():
        raise ValueError(f"refusing symlinked or redirected documentation path: {path}")
    if not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError(f"documentation write requires a single-link file: {path}")


def write_generated_contract_docs(repo_root: Path) -> dict[str, Any]:
    """Regenerate only the three named generated Markdown blocks."""
    blocks, receipt = build_generated_contract_blocks(repo_root)
    replacements: dict[Path, str] = {}
    for page, block in blocks.items():
        path = repo_root / page
        _safe_write(path)
        current = measured_read_text(path)
        anchor, before = ANCHORS[page]
        updated = _replace_block(current, _block_id(page), block, anchor, before)
        if updated != current:
            replacements[page] = updated
    # A malformed anchor or linked companion must fail before the first page is written.
    for page, updated in replacements.items():
        (repo_root / page).write_text(updated, encoding="utf-8")
    receipt["changed_pages"] = [page.as_posix() for page in replacements]
    receipt["unresolved_by_construction"].append(
        "Regeneration writes only the three named contract blocks; it does not run MkDocs or migration checks."
    )
    return receipt
