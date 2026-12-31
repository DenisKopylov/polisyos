# 11.01 — срез путей LLM и владельцев

## Основание и границы

Срез закреплён за Git 9897358b04fd66941737d501ebabdcd73d783d11. В git ls-tree найдено 3 082 tracked Python-файла под policy-engine/src/polisyos. Проверены вызовы фабрики, сырые GatewayLLMClient/SDK-конструкторы, OpenAI-compatible endpoints и видимые потребители. Рабочее дерево не использовалось как источник: параллельные незакоммиченные правки вокруг core.llm и фабрики не затрагивались. Внешних запросов и тестов не запускал.

LLMProducerIntent на этой ревизии несёт event_id, request_digest, key, model, provider (core/llm/settlement.py:52). ControlJobProducerBasis умеет сохранять фактическое начало вызова и перечитывать его (runtime/http/services/control/producer_basis.py), но в этих типах нет ссылки на контракт операции, входные refs, схему результата, потребителя, profile_id, endpoint fingerprint или разрешение на передачу. Наличие producer event/settlement поэтому не доказывает цепочку 11.01.

## Вызовы общей фабрики

В source видны 12 вызовов create_traced_gateway_client и её определение. Это точки создания клиента, а не доказательство, что каждый путь был запущен с живым transport. Пять runtime-точек:

- runtime/http/services/control/model_context.py:570 — dispatch_admission проверяет текущие права у POST; можно передать route budgets. Вывод — непроверенный context candidate в tenant CAS, есть read_context_candidate. Хорошие существующие компоненты, но нет общей сохранённой operation binding.
- runtime/http/services/control/nl_pipeline.py:766 — компилятор DesignProblem; producer ledger/store передаётся условно по run_id, но нет dispatch admission и route budget в этом месте. Следующий потребитель — N4 candidate generation.
- runtime/http/services/control/nl_pipeline.py:8928 — model-variant путь NL run; есть variant ID, call observer, run settlement и cache-reuse admission. Run/variant accounting не содержит контракта результата и exact consumer binding.
- runtime/quality/design_generation.py:2514 — N4 генератор кандидатных design proposals; store/observer опциональны, результат возвращается как DesignGenerationOrganRun/proposal source.
- runtime/quality/proving_ground/bounded_request_agent.py:1939 — G6 tool-loop; строит request envelope и tool registry, затем проецирует search/hypothesis/tool ledgers и candidate result. Фиксированные model/provider labels не заменяют profile/endpoint binding.

Семь Scientist-точек:

- scientist/governance/judge_output_binding.py:186 — source admission до dispatch; уже пишет output и _Binding с basis/output refs, provider ID, producer event, route attempt и request digest. Это ближайший существующий образец, но он не объединён с общим intent и не несёт operation/profile/endpoint binding.
- scientist/methods/discovery/workers/__init__.py:358 — skeptic отдаёт findings и WorkerExecutionProvenance вверх в discovery flow.
- scientist/policy_design/adversary.py:117 — propose отдаёт AdversarialScenarioBundle; в tracked source не найдено production construction/caller ScenarioAdversaryWorker, только публичная реализация и упоминание в README. Считать путь доступным через API, но его включение в продукт не установлено.
- scientist/policy_design/search.py:911 — клиент создаётся только для gateway_available; в _hybrid_seed_candidates нет generate, seeds строятся детерминированно. Не считать это внешним model POST; проверить, нужен ли этот probe вообще.
- scientist/policy_design/translator.py:249 — LLM переводит bundle в candidate PolicyBrief; он может сохраняться через persist_policy_brief, но входной материал и потребитель не читают общую binding запись.
- scientist/validation/citation_faithfulness.py:773 — строит bounded G6 span-support judge через модуль bounded_request_agent; результат поднимается в CitationFaithfulnessReport NL pipeline.
- scientist/validation/policy_verified/service.py:1043 — per-source-bundle verifier добавляет именно unresolved candidate gaps в SourceCoverageGap; consumer отчёта не должен превращать ответ модели в подтверждённое основание.

Ни один caller не передаёт типизированную операцию сквозь фабрику до фактического POST и точного чтения результата. Часть путей уже ограничивает dispatch или хранит run/response факты; это не закрывает общий binding.

## Внешние маршруты вне общей фабрики

**Data Forge / academic batch.** Здесь несколько отдельных прямых путей, их надо разбирать по операциям, а не объявлять одним универсальным маршрутом.

- _resolve_extract_providers.py:877 формирует прямой aiohttp /chat/completions; _resolve_extract_api.py запускает GonkaMultiKeyPool для extraction workers. То же shared pool импортируется scientist/methods/autotune/claim_adjudication_cli.py:48 и передаётся в run_academic_claim_adjudication. Владельцы — Academic extraction/read API и отдельный Scientist adjudication producer; точные operation contracts/consumer refs в provider event отсутствуют.
- llm_extractor.py:204,546 создаёт AcademicLLMClient с прямым aiohttp POST и retry; extraction pipeline потребляет content и пишет extracted JSONL. Это отдельный legacy/operational owner, не create_traced_gateway_client.
- article_extractor.py:1300+ предоставляет прямой GonkaChatClient; abstract_reextraction.py:611 использует его для объявленного subset run. Там уже есть manifest/config digest, candidate-only статус и per-call observations. Путь лучше сохранить как отдельную batch operation с общим binding/receipt, если владелец подтвердит, что он нужен; не заменять общей runtime-фабрикой автоматически.
- reextraction_transport.py:130,198 использует AsyncOpenAI к https://api.proxy.gonka.gg/v1/chat/completions для C1 campaign. Каждая попытка связывается с context/attempt ID, моделью, URL и prompt/response hashes; retries отключены в SDK. Campaign владеет retries и candidate artifact. Это более узкий уже ограниченный обход, но он не пишет общий LLMProducerIntent и не доказывает schema-to-consumer readback.

**Data Forge / legal batch.**

- spo_client.py:237,464 — прямой aiohttp Gonka client; legal/batch/pipeline.py:1016,1057 выбирает client/pool для SPO stage. Он возвращает claims/extraction и usage для batch pipeline. Нужна binding запись на stage/run/batch, точный source set, result schema и downstream claim/index consumer; provider retry — отдельные физические попытки.
- openai_batch_embeddings.py:276,325-326,399 — OpenAI SDK загружает input JSONL и отправляет /v1/embeddings batch; 563,578-584,630+ получает batch result, сопоставляет custom_id к таблице/ID, пишет shards и строит HNSW indexes. Это embedding/index operation, не chat candidate; binding должен сохранять input manifest/hash, model/dimension, batch ID, vector schema и exact index consumer. collect — получение результата, а не новая inference.

**Отдельная capability-проверка провайдера.** provider_verification.py:1685,1710 создаёт сырой GatewayLLMClient для каталога моделей и smoke checks. scientist/agent/eval_harness.py вызывает live smoke только при include_live_provider=True. Это probe operation, не product recommendation; её следует привязать к профилю/endpoint и verification artifact отдельно. Сырые GatewayLLMClient в factory.py и fallback_router.py — внутренние детали общей транспортной фабрики, не самостоятельные caller bypasses. Симулированные клиенты не делают внешнюю отправку.

Проверенные строковые маркеры прямых LLM endpoints/SDK вне Data Forge под lex не обнаружены; динамические импорты, aliases, конфигурационные transport plugins и скрытые вызовы через injected clients этим поиском не исключены.

## Переиспользование и следующий шаг

01/models/README.md и operation_families.json дают полезный индекс: 142 задачи/25 участков и маршруты 11.01, 11.02, 11.10, 11.11, 11.14, 11.15, Модели.01, Модели.13. Это снимок от a005e2c…, а не текущий call census. 05/ownership.py показывает полезный приём source/owner binding, 06/linkcalls.py связывает наблюдения с владельцами и disposition; они структурно переиспользуемы, но не сканируют LLM операции. 09/ownership-matrix.md про tenant/data access и не заменяет карту transport calls. В папках 01–10 отдельной текущей 11.01 карты не обнаружено.

Рекомендуемая миграция:

1. Владелец chokepoint: core.llm + scientist/orchestration/llm. Расширить существующий intent/reference минимальным typed binding: operation contract ref, входные refs + digest, output schema/version, exact consumer, profile_id + endpoint fingerprint, решение/основание разрешённой отправки. Не выводить эти поля из prompt или response.
2. В TracedLLMClient проверить binding при фактическом dispatch для каждой physical попытки, а не только при создании клиента. Записать его в persisted producer event/basis до POST; readback должен связывать exact event, response digest и тот же binding. Cache reuse отдельно отмечает origin event, не маскируясь под POST.
3. runtime/http/services/control проводит binding через producer_basis и run_lifecycle, затем переводит NL compiler/model variants, context candidate, N4 и G6 consumers на одну readback запись. judge_output_binding — расширить, не делать параллельный формат.
4. Для Scientist consumers подтвердить production reachability каждой callable точки; начать с discovery, translator, citation judge и policy-verified gaps. Search availability probe исключить из inference census; adversary либо подключить под конкретной операцией, либо оставить неактивным с явным owner decision.
5. Academic/legal batch owners решают для каждого прямого transport: перейти на общий chokepoint, добавить типизированный adapter/binding с сохранением уже существующего batch lifecycle, или обосновать out_of_scope по custody boundary. До решения не считать прямые routes покрытыми 11.01.
6. Закрывающий semantic test: заменить operation ref или input digest, передать response от другого event, сменить profile/fallback после admission и отменить перед POST. Consumer должен отказать/оставить candidate; наблюдаемое число POST должно быть нулевым при отказе. Тяжёлый live comparison остаётся отдельным испытанием.

Короткий pattern pass: выявлены P01/P02/P05/P07/P10/P12/P27/P31/P32/P33/P39 риски; target — один typed resolve-bind-verify chokepoint плюс владельческие bridges. Сейчас по caller census остаются bridge_missing/verification_missing для общего binding-to-consumer пути и semantic_test_missing для подмены/отмены. Профильные проверки, локальные budgets и event settlement сами по себе не закрывают эти пробелы.
