"""Generate and verify bounded API and migration contract documentation blocks."""

from __future__ import annotations

import ast
import hashlib
import importlib
import json
import sys
import tomllib
from collections.abc import Mapping
from html import escape
from pathlib import Path
from typing import Any

from tools.lib.fs import measured_is_file, measured_read_bytes, measured_read_text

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
MIGRATION_CONTRACTS_MODULE = Path("tools/ops_runners/migrations/contracts.py")
MIGRATION_RUNNER = Path("tools/ops_runners/migrations/migrate.py")
MIGRATION_GENERATION = Path("tools/ops_runners/migrations/generation.py")
MIGRATION_ENVIRONMENT = Path("tools/ops_runners/migrations/environment.py")
MIGRATION_SESSION_BRIDGE = Path("tools/ops_runners/migrations/session.py")
MIGRATION_GRAPH_BRIDGE = Path("tools/ops_runners/migrations/data_forge.py")
MIGRATION_REFERENCES = Path("tools/ops_runners/migrations/references.py")
MIGRATION_SELECTED_SESSION = Path("tools/ops_runners/migrations/selected_session.py")
MIGRATION_ARTIFACT_STORE = Path("src/polisyos/core/artifacts/store.py")
ENVIRONMENT_INPUTS = (Path("pyproject.toml"), Path("uv.lock"))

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
    MIGRATION_CONTRACTS_MODULE,
    MIGRATION_RUNNER,
    MIGRATION_GENERATION,
    MIGRATION_ENVIRONMENT,
    MIGRATION_SESSION_BRIDGE,
    MIGRATION_GRAPH_BRIDGE,
    MIGRATION_REFERENCES,
    MIGRATION_SELECTED_SESSION,
    MIGRATION_ARTIFACT_STORE,
)
PROBES = (*TARGET_PAGES, *SOURCE_PATHS, *ENVIRONMENT_INPUTS)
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
    text = str(value).replace("|", "&#124;").replace("\n", "<br>")
    # Double underscores in Python module names otherwise render as emphasis.
    if text.endswith(".py") and "`" not in text:
        return f"`{text}`"
    return text


def _schema_details(label: str, value: dict[str, Any]) -> str:
    """Keep a complete machine-readable schema available below the short field guide."""
    code = "```json\n" + canonical_json(value) + "\n```"
    return f'<details markdown="1">\n<summary>{escape(label)}</summary>\n\n{code}\n\n</details>'


def _table(headers: tuple[str, ...], rows: list[tuple[Any, ...]]) -> str:
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    lines.extend("| " + " | ".join(_cell(value) for value in row) + " |" for row in rows)
    return "\n".join(lines)


def _implementation_source_path(
    repo_root: Path, implementation: object, *, module_only: bool = False
) -> Path:
    """Resolve one registered implementation to its selected source file."""
    if not isinstance(implementation, str) or not implementation.strip():
        raise ValueError("migration implementation must be a non-empty source identity")
    module_name = implementation if module_only else implementation.rpartition(".")[0]
    if not module_name:
        raise ValueError(f"migration implementation has no module: {implementation!r}")
    if module_name.startswith("polisyos."):
        prefixes = (Path("src"),)
    elif module_name.startswith("tools."):
        prefixes = (Path(),)
    else:
        raise ValueError(f"unsupported migration owner module: {module_name!r}")

    root = repo_root.resolve()
    module_parts = tuple(module_name.split("."))
    candidates: list[Path] = []
    for prefix in prefixes:
        base = (root / prefix).joinpath(*module_parts)
        candidates.extend((base.with_suffix(".py"), base / "__init__.py"))
    selected: list[Path] = []
    for candidate in candidates:
        if not measured_is_file(candidate):
            continue
        if candidate.is_symlink():
            raise ValueError(f"migration implementation source is a symbolic link: {candidate}")
        resolved = candidate.resolve(strict=True)
        if resolved != candidate.absolute() or not resolved.is_relative_to(root):
            raise ValueError(f"migration implementation source escapes selected root: {candidate}")
        selected.append(candidate)
    if len(selected) != 1:
        raise ValueError(
            f"migration implementation must resolve to one source file: {implementation!r}"
        )
    return selected[0].relative_to(root)


def _source_data(
    repo_root: Path,
) -> tuple[dict[Path, str], list[dict[str, str]], list[dict[str, str]]]:
    """Read the named source set, registered implementation files and raw lock inputs."""
    root = repo_root.resolve()
    contract_text = measured_read_text(root / MIGRATION_TOML)
    contract = tomllib.loads(contract_text)
    implementation_paths: set[Path] = set()
    for table_name in ("helper_binding", "owner_route"):
        rows = contract.get(table_name)
        if not isinstance(rows, list):
            raise ValueError(f"migration contract {table_name} table is unavailable")
        for row in rows:
            if not isinstance(row, Mapping):
                raise ValueError(f"migration contract {table_name} contains a non-object row")
            implementation_paths.add(
                _implementation_source_path(
                    root,
                    row.get("implementation"),
                    module_only=(
                        table_name == "helper_binding" and row.get("route_kind") == "database_copy"
                    ),
                )
            )

    paths = list(SOURCE_PATHS)
    paths.extend(sorted(implementation_paths.difference(paths), key=lambda path: path.as_posix()))
    contents = {
        path: contract_text if path == MIGRATION_TOML else measured_read_text(root / path)
        for path in paths
    }
    manifest = [{"path": path.as_posix(), "sha256": sha256(contents[path])} for path in paths]
    environment_inputs = [
        {
            "path": path.as_posix(),
            "sha256": hashlib.sha256(measured_read_bytes(root / path)).hexdigest(),
        }
        for path in ENVIRONMENT_INPUTS
    ]
    return contents, manifest, environment_inputs


def _migration_contract_api(repo_root: Path, contents: Mapping[Path, str]) -> Any:
    """Resolve the contract owner from this checkout and bind its selected bytes."""
    module = importlib.import_module("tools.ops_runners.migrations.contracts")
    selected = (repo_root.resolve() / MIGRATION_CONTRACTS_MODULE).resolve(strict=True)
    imported = Path(module.__file__).resolve(strict=True)
    expected_hash = sha256(contents[MIGRATION_CONTRACTS_MODULE])
    if imported != selected or sha256(measured_read_text(selected)) != expected_hash:
        raise ValueError("migration route resolver differs from the selected source")
    return module


def _validated_migration_routes(
    repo_root: Path,
    contract: Mapping[str, Any],
    contents: Mapping[Path, str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], Any]:
    """Reconcile helper and owner routes against the current executable registry."""
    root = repo_root.resolve()
    contracts = _migration_contract_api(root, contents)
    helpers = contract.get("helper_binding")
    owner_routes = contract.get("owner_route")
    if not isinstance(helpers, list) or not isinstance(owner_routes, list):
        raise ValueError("migration helper and owner route tables are unavailable")

    helper_records: list[dict[str, Any]] = []
    for raw in helpers:
        if not isinstance(raw, Mapping) or not isinstance(raw.get("artifact"), str):
            raise ValueError("migration helper binding is malformed")
        binding = contracts.validate_helper_binding(raw["artifact"], root)
        expected_fields = {
            "artifact": binding.artifact,
            "owner": binding.owner,
            "version_owner": binding.version_owner,
            "route_kind": binding.route_kind,
            "implementation": binding.implementation,
            "version_pairs": [list(pair) for pair in binding.version_pairs],
            "migration_class": binding.migration_class,
            "cli": binding.cli,
        }
        # Unversioned helpers omit this optional list in the registry.
        declared = {"version_pairs": [], **raw}
        if any(declared.get(name) != value for name, value in expected_fields.items()):
            raise ValueError(f"helper binding changed while selected: {binding.artifact}")
        source = _implementation_source_path(
            root,
            binding.implementation,
            module_only=binding.route_kind == "database_copy",
        )
        helper_records.append(
            {
                **expected_fields,
                "implementation_source": source.as_posix(),
                "implementation_sha256": sha256(contents[source]),
            }
        )

    owner_records: list[dict[str, Any]] = []
    for raw in owner_routes:
        if not isinstance(raw, Mapping) or not isinstance(raw.get("artifact"), str):
            raise ValueError("owner migration route is malformed")
        route = contracts.owner_route_for(raw["artifact"], root)
        expected_fields = {
            "artifact": route.artifact,
            "owner": route.owner,
            "version_owner": route.version_owner,
            "route_kind": route.route_kind,
            "implementation": route.implementation,
            "version_source": route.version_source,
            "version_pairs": [list(pair) for pair in route.version_pairs],
            "registry_scope": route.registry_scope,
            "default_registered_edges": list(route.default_registered_edges),
        }
        if dict(raw) != expected_fields:
            raise ValueError(f"owner route differs from its registered contract: {route.artifact}")

        implementation = contracts.resolve_owner_route_implementation(route)
        module_name, separator, attribute_name = route.implementation.rpartition(".")
        if not separator:
            raise ValueError(f"owner implementation has no symbol: {route.implementation}")
        implementation_module = importlib.import_module(module_name)
        source = _implementation_source_path(root, route.implementation)
        selected_source = (root / source).resolve(strict=True)
        if (
            Path(implementation_module.__file__).resolve(strict=True) != selected_source
            or getattr(implementation_module, attribute_name, None) is not implementation
            or getattr(implementation, "__module__", None) != module_name
            or sha256(measured_read_text(selected_source)) != sha256(contents[source])
        ):
            raise ValueError(f"owner implementation differs from selected source: {route.artifact}")
        owner_records.append(
            {
                **expected_fields,
                "implementation_source": source.as_posix(),
                "implementation_sha256": sha256(contents[source]),
            }
        )

    if sha256(measured_read_text(root / MIGRATION_TOML)) != sha256(contents[MIGRATION_TOML]):
        raise ValueError("migration contract changed while routes were being resolved")
    return helper_records, owner_records, contracts


def _generation_cli_flags(source: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Read the generation and environment flags from the CLI parser AST."""
    tree = ast.parse(source)
    main = next(
        (
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "main"
        ),
        None,
    )
    if main is None:
        raise ValueError("migration CLI main function is unavailable")
    group_names: set[str] = set()
    for node in ast.walk(main):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        call = node.value
        if (
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "add_argument_group"
            and call.args
            and isinstance(call.args[0], ast.Constant)
            and call.args[0].value == "isolated, inactive generation"
        ):
            group_names.update(target.id for target in node.targets if isinstance(target, ast.Name))
    if len(group_names) != 1:
        raise ValueError("migration generation CLI argument group is missing or ambiguous")

    generation_flags: set[str] = set()
    all_flags: set[str] = set()
    for node in ast.walk(main):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "add_argument" or not node.args:
            continue
        argument = node.args[0]
        if not isinstance(argument, ast.Constant) or not isinstance(argument.value, str):
            continue
        flag = argument.value
        if not flag.startswith("--"):
            continue
        all_flags.add(flag)
        if isinstance(node.func.value, ast.Name) and node.func.value.id in group_names:
            generation_flags.add(flag)
    if not {"--generation", "--dry-run", "--expected-plan"}.issubset(generation_flags):
        raise ValueError("migration generation CLI is missing its inactive-plan controls")
    if "--check-environment" not in all_flags:
        raise ValueError("migration CLI environment check flag is unavailable")
    return tuple(sorted(generation_flags)), tuple(sorted(all_flags))


def _literal_function_mapping_value(
    source: str, function_name: str, variable_name: str, key: str
) -> str:
    """Extract one string value from a function's literal dictionary assignment."""
    tree = ast.parse(source)
    function = next(
        (
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == function_name
        ),
        None,
    )
    if function is None:
        raise ValueError(f"migration generation function is unavailable: {function_name}")
    for node in ast.walk(function):
        if isinstance(node, ast.Assign):
            targets = node.targets
            value = node.value
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
            value = node.value
        else:
            continue
        if not any(
            isinstance(target, ast.Name) and target.id == variable_name for target in targets
        ):
            continue
        if not isinstance(value, ast.Dict):
            continue
        for key_node, value_node in zip(value.keys, value.values, strict=True):
            if (
                isinstance(key_node, ast.Constant)
                and key_node.value == key
                and isinstance(value_node, ast.Constant)
                and isinstance(value_node.value, str)
            ):
                return value_node.value
    raise ValueError(f"migration generation source does not declare {variable_name}.{key}")


def build_generated_contract_blocks(repo_root: Path) -> tuple[dict[Path, str], dict[str, Any]]:
    contents, manifest, environment_inputs = _source_data(repo_root)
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
    environment_model = getattr(migration_module, "MigrationEnvironment", None)
    if environment_model is None or environment_model.__module__ != migration_module.__name__:
        raise ValueError("canonical MigrationEnvironment model is unavailable")
    environment_schema = environment_model.model_json_schema(mode="validation")
    if not isinstance(environment_schema, dict) or not isinstance(
        environment_schema.get("properties"), Mapping
    ):
        raise ValueError("MigrationEnvironment schema fields are unavailable")
    environment_schema_hash = _digest(environment_schema)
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
    migration_contract = tomllib.loads(contents[MIGRATION_TOML])
    root_contract = migration_contract.get("migration_contracts")
    classes = migration_contract.get("migration_class")
    bindings = migration_contract.get("helper_binding")
    if (
        not isinstance(root_contract, Mapping)
        or not isinstance(classes, list)
        or not isinstance(bindings, list)
    ):
        raise ValueError("migration-contracts.toml class/binding tables are unavailable")
    helper_records, owner_routes, route_api = _validated_migration_routes(
        repo_root, migration_contract, contents
    )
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
            item["artifact"],
            item["owner"],
            item["route_kind"],
            item["version_pairs"],
            item["migration_class"],
            item["cli"],
            item["implementation"],
            item["implementation_source"],
        )
        for item in helper_records
    ]
    class_table = _table(
        ("Class", "Owner", "Runtime", "Draft", "Legacy", "Release gate", "Operator docs"),
        class_rows,
    )
    binding_table = _table(
        (
            "Artifact",
            "Owner",
            "Route",
            "Version pairs",
            "Class",
            "CLI",
            "Implementation",
            "Source file",
        ),
        binding_rows,
    )
    owner_route_table = _table(
        (
            "Artifact",
            "Owner",
            "Version owner",
            "Route",
            "Implementation",
            "Version source",
            "Version pairs",
            "Registry scope",
            "Default edges",
            "Source file",
        ),
        [
            (
                item["artifact"],
                item["owner"],
                item["version_owner"],
                item["route_kind"],
                item["implementation"],
                item["version_source"],
                item["version_pairs"],
                item["registry_scope"],
                item["default_registered_edges"],
                item["implementation_source"],
            )
            for item in owner_routes
        ],
    )
    matching_helpers = [item for item in helper_records if item["artifact"] == rule["family"]]
    matching_owner_routes = [item for item in owner_routes if item["artifact"] == rule["family"]]
    if matching_helpers:
        binding_note = f"Matching helper binding(s): `{_cell(matching_helpers)}`."
    elif matching_owner_routes:
        selected = matching_owner_routes[0]
        binding_note = (
            f"The selected `{rule['family']}` rule uses the registered owner route "
            f"`{selected['implementation']}`. Owner routes are a separate contract from the "
            "helper-binding CLI census; this route does not grant use of the source material."
        )
    else:
        binding_note = (
            f"No helper or owner route names family `{rule['family']}` in this TOML snapshot. "
            "The selected persistence rule is not represented by a registered migration route."
        )
    promotion = route_api.evaluate_promotion_gate(dict(migration_contract))
    generation_flags, all_cli_flags = _generation_cli_flags(contents[MIGRATION_RUNNER])
    activation_value = _literal_function_mapping_value(
        contents[MIGRATION_GENERATION], "run_generation", "plan", "activation"
    )
    terminal_state = _literal_function_mapping_value(
        contents[MIGRATION_GENERATION], "run_generation", "summary", "state"
    )
    environment_doc = _docstring(contents[MIGRATION_ENVIRONMENT], "inspect_migration_environment")
    generation_doc = _docstring(contents[MIGRATION_GENERATION], "run_generation")
    graph_doc = _docstring(contents[MIGRATION_GRAPH_BRIDGE], "prepare_graph")
    environment_table = _table(
        ("MigrationEnvironment field",),
        [(name,) for name in environment_schema["properties"]],
    )
    environment_input_table = _table(
        ("Environment input (raw bytes)", "SHA-256"),
        [(item["path"], item["sha256"]) for item in environment_inputs],
    )
    graph_route = next(
        (item for item in owner_routes if item["artifact"] == "data_forge_schema_graph"),
        None,
    )
    if graph_route is None:
        raise ValueError("registered Data Forge graph owner route is unavailable")
    graph_note = (
        f"`prepare_graph` follows the registered owner. {graph_doc} The contract declares default edges "
        f"`{_cell(graph_route['default_registered_edges'])}`. The standard CLI supplies no "
        "application registry. It has no production migration edge by default. "
        "A missing per-call path stops migration before writing."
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
            "### Registered owner routes outside helper bindings",
            "",
            owner_route_table,
            "",
            graph_note,
            "",
            "### Offline environment and inactive generations",
            "",
            f"Environment preflight (`--check-environment`): {environment_doc}",
            "",
            environment_table,
            "",
            environment_input_table,
            "",
            f"Generation options registered under the isolated generation group: `{_cell(generation_flags)}`. Other CLI options include environment preflight `{_cell([flag for flag in all_cli_flags if flag == '--check-environment'])}`.",
            "",
            generation_doc,
            "",
            f"The plan records activation as `{activation_value}` and ends in `{terminal_state}` after reconciliation. The documentation generator does not execute the environment check or a migration.",
            "",
            f"Promotion readiness is separately `{promotion.status}` with blockers `{_cell(promotion.blockers)}`; conversion and an inactive generation do not authorize activation or source admission.",
            "",
            "### Selected local record-session rule and lifecycle",
            "",
            _table(("Rule property", "Value"), list(rule.items())),
            "",
            binding_note,
            "",
            "For an existing CAS source, `--source-cas` reads the exact selected RecordSession manifest and payload through the selected-session reader; the input ArtifactRef alone does not establish the source profile.",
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
            f"MigrationEnvironment schema SHA-256 `{environment_schema_hash}`. The source manifest below binds CLI, generation, environment, resolver, bridge and registered converter files; environment inputs are hashed from raw bytes.",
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
        "migration_helper_bindings": len(helper_records),
        "migration_owner_routes": owner_routes,
        "migration_environment_schema_sha256": environment_schema_hash,
        "environment_inputs": environment_inputs,
        "generation_cli": {
            "options": list(generation_flags),
            "plan_activation": activation_value,
            "terminal_state": terminal_state,
        },
        "promotion_gate": {"status": promotion.status, "blockers": list(promotion.blockers)},
        "source_manifest": manifest,
        "target_pages": [page.as_posix() for page in TARGET_PAGES],
        "unresolved_by_construction": [
            "The receipt schema includes selected references, manifests and artifact IDs. Other transitive Python imports and subprocess reads fall outside the explicit file list.",
            "Model validators are not encoded by JSON Schema; their current implementation is SHA-256 bound to the published block.",
            "The content gate is limited to the named response closure and migration lifecycle owner set; other prose and runtime behavior remain unmeasured.",
            "Environment lock inputs are hashed, but no --check-environment run occurs here; installed components, Python/platform values, and enforcement of process network policy remain unresolved by construction.",
            "Data Forge per-call registry instances and caller-supplied callbacks are not enumerated. The contract lists no default edges; no production graph migration edge is asserted.",
            "Generated documentation does not execute or authorize a migration; source fingerprints do not attest to an actual generation, persisted receipt readback, or activation decision.",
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
