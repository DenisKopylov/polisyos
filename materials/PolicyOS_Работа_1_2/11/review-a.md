# Независимая проверка public-surface записей

**Срез:** ветка `codex/policyos-unified`, HEAD `f91740c712bb5e8e083f3f7eddb4c91925671a11`; рабочее дерево грязное (есть чужие незакоммиченные изменения). SHA-256 текущих байтов `architecture/public_surface/inventory.json`: `4567d50f4ba0b68cc6ac791f79ee14bfbabbf657f34b069aad23d48084278452`. Перечень файлов взят по заданному выражению из `11/release-post8.txt.gz`; вывод ниже относится к текущим on-disk исходникам и указанному inventory, не утверждает, что они совпадают с исходным release-post8 snapshot.

Проверены все 17 `python-public-api` записей в первых 12 выбранных фрагментах. Применялось правило `contract.toml`: поддерживаемый entrypoint и точное имя экспорта должны присутствовать в inventory; путь, которого там нет, считается внутренним. Методы проверены как поведение экспортированного класса, а не как отдельные exports. `release-fragments/README.md` прямо говорит, что `public_surface_inventory_reviewed=true` — заявление потребителя, а не доказательство. Тесты не запускал; файлы evidence читал статически. Подтверждены 14 Python API записей (у B154 — DTO часть); одна запись исключена как tool-result surface, две не установлены по inventory/точному API.

## Результаты

### `2026-10-09-e02-c12-catalog-search-status.toml`

- **`catalog-result-search-status-python-dtos` — подтверждено.** `CatalogEmbeddingProfile` (`types.py:36`), `CatalogQueryGenerationContext` (`:69`), `DatasetSearchResult` (`:115`), `DatasetSearchResponse` (`:183`); `DatasetCatalogGraph.search_datasets_with_status` (`search.py:781`). Inventory: `polisyos.data_forge.read_api.catalog`, `public_experimental`; перечислены все четыре DTO и `DatasetCatalogGraph`. Это методы экспортированного класса, при этом старый `search_datasets` остаётся list-returning. Evidence: `test_store.py`, academic `test_knowledge_tools.py`, `test_workspace_loop.py`; README/status behavior подтверждается кодом и тестами.

### `2026-10-14-lex-runtime-material-binding-candidate.toml`

- **`scientist-legal-tool-status-envelope` — не засчитываю как отдельный Python API.** Реальный Python producer — `KnowledgeToolkit.assemble_legal_candidate_pack` (`scientist/agent/knowledge_tools.py:519`), зарегистрирован adapter-ом (`tools/knowledge_tools_adapter.py:37`); он возвращает `LegalCandidatePack` с `legal_retrieval_status` (`policy_verified/models.py:83,97`). Но запись описывает registered tool result/JSON surface, а не отдельное экспортированное Python имя; тот же typed field покрыт следующей записью. Evidence: `test_knowledge_tools_adapter.py`, `test_policy_verified_nodes.py`.
- **`policy-verified-candidate-pack-retrieval-status-public-api` — подтверждено.** `LegalCandidatePack.legal_retrieval_status` (`policy_verified/models.py:83,97`). Inventory: `polisyos.scientist.validation.policy_verified`, `public_stable`; exports `LegalCandidatePack` и `LegalRetrievalStatus`. Evidence: `test_policy_verified_nodes.py`; `scientist/agent/README.md:82-88` описывает сохранение статуса по query/route.
- **`legal-same-call-query-status-api` — подтверждено.** `LegalKnowledgeGraph.hybrid_search_with_status` (`lex/knowledge/search.py:543`) возвращает результаты вместе с typed outcome того же вызова. Inventory: `polisyos.lex.knowledge`, `public_stable`; exports `LegalKnowledgeGraph`. Это поведение метода экспортированного класса. Evidence: `test_emb_03.py`, `test_knowledge_tools_adapter.py`, `test_knowledge_benchmark.py`.
- **`legal-runtime-material-owner-api` — подтверждено.** `LegalRuntimeMaterialError` (`data_forge/domains/legal/runtime_material.py:107`) и `LegalRuntimeMaterialOwner` (`:567`). Inventory: `polisyos.data_forge.read_api.legal`, `public_experimental`; оба имени перечислены среди exports. Evidence: `test_emb_03.py`, adapter/benchmark tests; README Lex описывает owner-issued handle и material revalidation.

### `2026-10-17-e02-common-text-facade.toml`

- **`e02-common-text-facade` — подтверждено.** `collapse_ws` (`common/text/__init__.py:13`). Inventory: `polisyos.common.text`, `public_stable`, export `collapse_ws`. Facade/module route и функция identity — разные факты: export есть, а сохранение identity подтверждает `test_lex_text.py` и README `common/README.md:65-67`. Одна ссылка evidence в fragment (`src/polisyos/common/text.py`) устарела: текущий owner — package `text/__init__.py`; остальные evidence и inventory совпадают.

### `2026-10-17-scholar-contract-owner-consolidation.toml`

- **`scholar-contract-owner-consolidation` — подтверждено для root exports.** `KnowledgeBundlePayloadV1` (`core/contracts/scholar.py:249`), `EnrichmentReportV1` (`:282`), `EnrichResultV1` (`:302`) re-export-ятся через `polisyos.core.contracts`. Inventory: root entrypoint `polisyos.core.contracts` входит в `public_stable` `polisyos.core` и содержит эти exports. Deep module `polisyos.core.contracts.scholar` отдельно не указан; публичность подтверждает именно root re-export, который назван в записи. Evidence: `test_root_layout_migration.py`; `core/contracts/README.md:156-158` фиксирует owner и неизменность persisted JSON.

### `2026-10-19-e02-b154-batch-completion-lifecycle.toml`

- **`e02-b154-batch-completion-lifecycle` — подтверждено для Python DTO; CLI часть не Python API.** `BulkVerificationReport` (`core/artifacts/signing.py:123`) и `BulkSigningReport` (`:184`). Inventory: `polisyos.core.artifacts`, `public_stable`, оба exports. Lifecycle fields меняют поведение/содержимое DTO; batch CLI JSON output — отдельная CLI surface. Evidence: `test_b154_batch_completion.py`, `test_cli_signing.py`; `core/artifacts/README.md:349-357` уточняет status semantics.

### `2026-10-19-e02-core-cas-read-only-public-api.toml`

- **`e02-core-cas-read-only-public-api` — подтверждено.** `ReadOnlyFileSystemCAS` (`core/artifacts/store.py:7298`), методы `get_manifest_by_profile` (`:7367`), `get_raw_manifest_bytes` (`:7375`) и `verify` (`:7439`). Inventory: `polisyos.core.artifacts`, `public_stable`; class экспортирован, методы — его поведение. Evidence: `test_artifact_store_protocol.py`, `test_derived_observations.py`; `core/artifacts/README.md:85-90` описывает read-only facade.

### `2026-10-19-e02-lineage-batch-resolution.toml`

- **`fabric-lineage-ref-profile-bound-artifact-context` — подтверждено.** Конкретный `polisyos.fabric.LineageRef` — `fabric/evidence/decision_data.py:290`, с `artifact_ref_provenance` и `source_run_id` (`:305-307`); фасад re-export (`fabric/__init__.py:227`). Inventory: `polisyos.fabric`, `public_stable`, export `LineageRef`. Одноимённый `core.contracts.runtime.LineageRef` — другая модель и не является source этого facade API. Evidence: `test_fabric_decision_data_profile_binding.py`, runtime lineage route tests.

### `2026-10-19-semantic-epoch-owner-reader-profile-contract.toml`

- **`semantic-epoch-owner-statement-core-read-contract` — не установлено как public API по текущему inventory.** `load_verified_epoch_statement` определён в `core/contracts/epoch.py:573`; точного entrypoint `polisyos.core.contracts.epoch` в inventory нет. В текущем исходнике root facade содержит lazy mapping для имени, но inventory export `load_verified_epoch_statement` не перечисляет; значит inventory не подтверждает его как public export, а fragment указывает deep path, который по contract считается internal. Evidence тестов подтверждает поведение reader-а, не его публичный статус.

### `2026-10-20-e02-b200-artifact-aware-aggregation.toml`

- **`e02-b200-selected-view-aggregation` — подтверждено.** `aggregate_persisted_envelope_views` (`aggregator.py:650`), `persist_aggregated_envelope` (`:718`), `load_aggregated_envelope_fresh` (`:734`). Inventory: `polisyos.foundry.uncertainty`, `public_stable`; все три exports. Evidence: unit/integration `test_artifact_aware_aggregation.py`, uncertainty README.
- **`e02-b200-unverified-in-memory-origin-labels` — подтверждено как изменение поведения.** `aggregate_envelopes` (`aggregator.py:200`) — inventory export в том же `public_stable` entrypoint. Запись меняет доверие к caller-authored origin labels, а не экспорт имени. Evidence: `test_uqs_01.py`, unit/integration aggregation tests; README `uncertainty/README.md:184-187`.

### `2026-10-20-e02-batch-verification-authorization-loss.toml`

- **`e02-batch-signature-verification-scope-loss` — подтверждено.** `BatchAuthorizationLossSignal` (`core/artifacts/batch_control.py:14`) и `FileSystemCAS.verify_all_signatures` (`core/artifacts/store.py:3641`). Inventory: `polisyos.core.artifacts`, `public_stable`; export есть для класса и `FileSystemCAS`, а `verify_all_signatures` проверен как методное поведение. Evidence: `test_b154_batch_completion.py`, `test_cli_signing.py`; `core/artifacts/README.md:218-225,359-361`.

### `2026-10-20-e02-c05-wvs-registry-discovery-refusal.toml`

- **`e02-wvs-registry-read-api` — подтверждено.** `WVSIndicatorRegistryReadError` (`data_forge/read_api/catalog.py:1172`) и `read_wvs_indicator_registry` (`:1176`). Inventory: `polisyos.data_forge.read_api.catalog`, `public_experimental`; оба exports. Evidence: `test_wvs_indicator_registry.py`, `test_wvs_catalog_discovery.py`.
- **`e02-fabric-catalog-registry-schema-refusal` — подтверждено.** `CatalogRegistrySchemaError` (`fabric/connectors/types/connector_types.py:214`). Inventory: `polisyos.fabric.connectors`, `public_stable`, export есть. Evidence: `test_wvs_catalog_discovery.py`; `fabric/README.md:53,68-72` описывает typed refusal.

### `2026-10-20-e02-chronology-query-context-codec.toml`

- **`e02-chronology-query-context-codec` — не установлено как Python public API change.** Inventory root `polisyos.core.contracts` экспортирует `NativeChronologyQuery` (`core/contracts/chronology.py:188`), но запись не называет изменённое публичное имя/метод. Строгая framed-проверка находится в underscore helper `core/contracts/epoch.py:360` и reader-е `:573`; `polisyos.core.contracts.epoch` не поддержан отдельным entrypoint и новый `load_verified_epoch_statement` отсутствует в inventory exports. Тест bridge (`test_semantic_epoch_chronology_bridge.py`, около строк 594-602) показывает, что `NativeChronologyQuery.model_validate_json` сам принимает noncanonical JSON; изменение относится к внутреннему owner reader, а не к подтверждённому поведению публичной модели.

## Gate и границы вывода

Для выбранных 12 фрагментов gzip содержит 17 API records и 15 ошибок вида `python public API change requires public_surface_inventory_reviewed=true`; два вложенных true находятся у `policy-verified-candidate-pack-retrieval-status-public-api` и `legal-same-call-query-status-api`. Ошибка gate остаётся: marker — consumer assertion, а не результат этой проверки. По трём строкам с неверной/неустановленной классификацией (tool-result row и две reader/codec rows) marker не следует ставить как способ пройти gate: сначала исправить тип/точный public surface или обновить inventory. Репозиторий этой проверкой не менялся; облачные полномочия, ownership approval и release approval не заявляются.
