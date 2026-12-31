# 07.08 · Разногласия по именам

876963faaa6b487ad5f5d8364fa3596770fc4a6c

Для каждой строки указаны текущий владелец, идентификатор файла в Git и решение. Полные адреса исходных вариантов, подписи для каждой локали и читающие файлы с версиями хранятся в соседнем .gz. Удержанные имена остаются прежними. Разрешённые замены проверяются на полном наборе вызовов в 07.10.

### 1 · Data Fabric / Governance Engine / uncertainty envelope

`policy-engine/apps/runtime-dashboard/src/features/landing/components/CapabilitiesGrid.tsx` · `702091faec80432c9fd72e2d565d190ccb1da4f0`

Выводы на главной странице.

**keep** · Grid выбирает два разных ключа. Timeline объясняет предел вывода, а не право публикации.

- `landing.dataFabric.title` · keep · en Data sources / uk Джерела даних
- `landing.governanceEngine.title` · keep · en Policy checks / uk Перевірки умов політики
- `landing.stepDecisionDescription` · keep · en Evidence for the decision and limits on what can be concluded / uk Докази для рішення та межі висновків

### 2 · R16

`E02-REMAINING-WORK-PLAN.md` · `c724c3e7c794784e4e081233a636cf0abb86a8d5`

Исторический журнал E02 с двумя разными запусками под локальным номером R16.

**keep** · Разные строки журнала связывают локальный номер с разными запусками. В истории различаем запуск по предмету и версии.

### 3 · PAO-R16

`policy-engine/docs/research/policy-operations-and-real-world-runtime-backlog.md` · `55e269e86221ad0b6a0451ccbf62341b3530d2e2`

Исследовательский пункт PAO-R16 в отложенном backlog.

**keep** · Стабильная ссылка ведёт на наблюдение за практикой на местах, без роли администратора.

### 4 · GX

`policy-engine/docs/plans/active/layer3-slices/GX-universal-free-growth-runtime-hardening.md` · `a0e97d91184343ea215b9812cf66558d8900d2c0`

Заголовок активного плана и исторический ID GX относятся к разным читателям.

**keep** · Название документа и пространство его исторических ссылок раздельны. Смена ID порвала бы ссылки.

### 5 · N11

`E02-REMAINING-WORK-PLAN.md` · `c724c3e7c794784e4e081233a636cf0abb86a8d5`

Архивный сценарий N11 в E02 отличается от журнала GY-N11.

**keep** · Идентификатор архивного сценария нельзя распространить на другое исследование N11.

### 6 · build_g1_request_dicts_from_data_home

`policy-engine/src/polisyos/runtime/quality/proving_ground/pinned_route_demand_home.py` · `2b7a5967088840bdccf6a8931f907d6587c622db`

Внутренняя функция собирает запросы G1 для поиска оснований контрольного дела.

**rename** → `build_case_grounding_search_requests` · Входы поиска оснований для одного дела, порядок кортежа и ссылки сохраняются при переносе вызова substrate_grounding_search.

### 7 · build_g2_request_dict_from_data_home

`policy-engine/src/polisyos/runtime/quality/proving_ground/pinned_route_demand_home.py` · `2b7a5967088840bdccf6a8931f907d6587c622db`

Внутренняя функция собирает отдельный запрос G2 для причинного прогноза.

**rename** → `build_case_causal_forecast_request` · Одиночный запрос прогноза, три ветви causal_forecast_search и прежний отказ при отсутствии данных.

### 8 · build_g4_promotion_request_dicts_from_data_home

`policy-engine/src/polisyos/runtime/quality/proving_ground/pinned_route_demand_home.py` · `2b7a5967088840bdccf6a8931f907d6587c622db`

Внутренняя функция формирует запросы G4 для допуска результатов-кандидатов.

**rename** → `build_case_candidate_admission_requests` · Пакет запросов на допуск кандидатов. Вызывается из governed_promotion_gate. Порядок и статус проверки сохраняются.

### 9 · build_g5_demand_pull_dict_from_data_home

`policy-engine/src/polisyos/runtime/quality/proving_ground/pinned_route_demand_home.py` · `2b7a5967088840bdccf6a8931f907d6587c622db`

Внутренняя функция G5 создаёт запрос на недостающие данные.

**rename** → `build_case_data_acquisition_request` · Функция строит запрос на данные для proving_ground_conversion. Она не выдаёт данные или право доступа.

### 10 · n5_numerical_body_payload

`policy-engine/src/polisyos/runtime/http/services/acquisition_n5_projection.py` · `029d4dccc6d7be4507b9cd0daaa7e41da4d16e5d`

Приватный builder payload для результата симуляции кандидата N5.

**rename** → `build_candidate_simulation_result_payload` · Общая сборка численной части ответа для маршрута и диагностики. Остаются единицы, DTO, статус кандидата и publication_authority=False.

### 11 · EpochCustodyAuditReceipt

`policy-engine/src/polisyos/runtime/quality/epoch_custody_audit.py` · `9273b99127720f1f8ade052fc91cab8da23ac7c1`

Типизированная запись результата вызова провайдера аудита контрольной отметки.

**needs evidence** · В отчёте сохраняется факт вызова проверки якоря эпохи. Смена имени модели затрагивает заголовок производной схемы v1. Совместимость схемы и чтение внешних записей не установлены.

### 12 · N9PromotionEvidenceBridgeRecord

`policy-engine/src/polisyos/runtime/quality/promotion_sequence.py` · `2d585e49a5a62f9136ba95d1d279ec070b33f9ba`

Запись связывает кандидат продвижения, артефакты evidence и provenance проверки.

**needs evidence** · Тип экспортирован через __all__. Четыре поколения привязок, исторические парсеры и старые результаты проверки требуют совместной проверки публичного API и идентичности при восстановлении.

### 13 · BERL / Bounded Explanation Reliability Layer

`policy-engine/src/polisyos/berl/README.md` · `7d25f4b6e64934dc5485f82bdb163b28910af251`

Пользовательское название BERL в документации и машинные имена пакета.

**keep** · BERL остаётся именем пакета. Пояснение относится только к надёжности объяснения прогноза.

### 14 · evaluate_legality

`policy-engine/src/polisyos/lex/api.py` · `41d7328852f7f1a6f669f02faebdd88068334fe9`

Публичный Lex API вызывает настроенный evaluator и возвращает отчёт с предложениями.

**keep** · Открытый Lex принимает также запрос NormPack, выбирает evaluator по eval_policy_id и возвращает предложения изменений. Предложенное имя сузило бы фактический контракт.

### 15 · Scientific NCM R16

`E02-WORK-PLAN.md` · `f3d13e9953380880c1b958ea609a4ff4699e98af`

Архивная внутренняя попытка научной последовательности в E02.

**keep** · Исследовательский идентификатор относится к зафиксированным B2/B3 и не сообщает об одобрении.

### 16 · _n11_owner_projection

`policy-engine/src/polisyos/runtime/quality/promotion_sequence.py` · `2d585e49a5a62f9136ba95d1d279ec070b33f9ba`

Приватный нормализатор scalar и коллекций для журнала promotion.

**rename** → `_normalize_owner_value_for_ledger` · Локальная рекурсивная нормализация для журнала. Сохраняются repr числа, ошибки и хеши.

### 17 · _NLCandidateN5Checkpoint

`policy-engine/src/polisyos/runtime/http/services/control/job_nl_execution.py` · `d7438c69bccfab4cb69c163cbce6b1946b1e595b`

Приватная сериализуемая checkpoint модель перед value projection.

**rename** → `_CandidateSimulationCheckpoint` · Тип является внутренним checkpoint перед проекцией. Сохраняются полное schema_name, версия, цель и запрет публикации.

### 18 · _runtime_quality_historical_report_materialization_input_is_verified

`policy-engine/src/polisyos/runtime/http/services/control/nl_pipeline.py` · `0c1e128cbef062e6d6c9f0699c83ca87ba2fef5f`

Приватная проверка CAS lineage при восстановлении исторического отчёта.

**rename** → `_verify_historical_report_materialization_input` · Владелец проверяет материализацию по точным ссылкам CAS. Сохраняются отказ при подмене и прямой вызов из теста восстановления.

### 19 · GX-2026-04-DEEP-001

`policy-engine/architecture/exceptions/guardrails.toml` · `d9b1108ade75bb80a3df52f4afb6a4bb79b9acc3`

Примерный ключ исключения в комментарии architecture guardrails.

**rename** → `EXAMPLE-DEEP-IMPORT-001` · Номер расположен в закомментированном примере. Действующие исключения и их коды не меняются.

### 20 · normalize_runtime_claim_registry

`policy-engine/src/polisyos/evidence/claims/claim_registry.py` · `2fa11376bb5f211436d181332e95cef992fca0c5`

Реестр claims смешивает нормализацию формы и runtime issues в двух слоях.

**needs evidence** · У слоя evidence и runtime разные обязанности нормализации, диагностик и допустимости. Простой перенос поменяет направление импорта либо молча потеряет расчёт статуса.

### 21 · test_run_foundry_ws9_frontier_demo_emits_json_payload

`policy-engine/tests/e2e/demos/test_run_foundry_ws9_frontier_demo.py` · `2665e491627104180b1b30aef34661a62431d57f`

Имя e2e test функции скрывает проверяемые свойства demo.

**rename** → `test_method_demo_reports_proximal_bridge_transformer_fit_and_text_backend` · Тест демонстрации проверяет результат JSON для конкретных методов. Имя не описывает запуск производственного расчёта.

### 22 · test_phase0_quality_validation_deterministic_e2e

`policy-engine/tests/integration/test_phase0_quality_validation.py` · `c85d69175b250e842ba471a1f7e7ea75bd188b91`

Integration test проверяет синтетический claim admission с подменёнными источниками.

**rename** → `test_quality_admission_with_synthetic_sources_and_mocked_dependencies` · Тест использует синтетические источники и подмены зависимостей. Исторические команды воспроизведения хранят старое имя.

### 23 · W5-K01

`policy-engine/docs/system-design-decisions/wave5-evidence-substitution-ratification.md` · `367c21f0f6c3171a72d8ced5e8bf9643ae0de552`

Первый отдельно ratified инвариант wave 5.

**keep** · Это самостоятельный ratified инвариант о пробеле для конкретного объекта.

### 24 · W5-K02

`policy-engine/docs/system-design-decisions/wave5-evidence-substitution-ratification.md` · `367c21f0f6c3171a72d8ced5e8bf9643ae0de552`

Второй отдельно ratified инвариант wave 5.

**keep** · Соответствие интерфейса не доказывает понимание оператора.

### 25 · W5-K03

`policy-engine/docs/system-design-decisions/wave5-evidence-substitution-ratification.md` · `367c21f0f6c3171a72d8ced5e8bf9643ae0de552`

Третий отдельно ratified инвариант wave 5.

**keep** · Наблюдение после запуска не заменяет допущенную причинную диагностику.

### 26 · W5-K04

`policy-engine/docs/system-design-decisions/wave5-evidence-substitution-ratification.md` · `367c21f0f6c3171a72d8ced5e8bf9643ae0de552`

Четвёртый отдельно ratified инвариант wave 5.

**keep** · Защитная реакция и безопасный исход не подтверждают причинность.

### 27 · W5-K05

`policy-engine/docs/system-design-decisions/wave5-evidence-substitution-ratification.md` · `367c21f0f6c3171a72d8ced5e8bf9643ae0de552`

Пятый отдельно ratified инвариант wave 5.

**keep** · Актуальность решения зависит от изменяемых сведений и ограничена временем.

### 28 · W5-K06

`policy-engine/docs/system-design-decisions/wave5-evidence-substitution-ratification.md` · `367c21f0f6c3171a72d8ced5e8bf9643ae0de552`

Шестой отдельно ratified инвариант wave 5.

**keep** · Перевод и структурный паритет не устанавливают полномочия исходного языка.

### 29 · N5

`policy-engine/apps/runtime-dashboard/src/shared/i18n/locales/ru.json` · `1d0e5d3d3c6256830f889a532b6be2f1c8318ce9`

Русские сообщения о стадии N5 и лимите стандартного worker.

**needs evidence** · Оба ключа ru вне действующего HTML-экспорта. Английская и украинская пауза и остановка по лимиту различаются. Нет русского читателя на этих двух адресах.

- `common.admissionRecovery.continuation.pauseRequested` · needs evidence · en Pause requested. The job will continue until the selected simulation checkpoint (N5) is confirmed. / uk Запит на паузу отримано. Завдання триває, доки не буде підтверджено вибрану контрольну точку симуляції (N5). / ru Пауза запрошена. Задание выполняется до подтверждения выбранной контрольной точки этапа расчёта кандидата (N5).
- `pages.runs.candidateSimulation.capacityStop` · needs evidence · en The traversal stopped at the standard N5 simulation-call limit. It is not known whether the pending step requires more computation. / uk Виконання симуляції зупинено на стандартному ліміті викликів N5. Потребу в обчисленні для наступного вузла не встановлено. / ru Обход остановлен из-за достижения лимита вызовов стандартного расчёта кандидата (N5). Не установлено, нужно ли рассчитывать ожидающий дочерний узел.

### 30 · generate-ir-schema

`policy-engine/tools/quality/diagnostics/generate_ir_schema.py` · `945074d31c6158d68c6dd49b2e67f0383850316b`

Каноническая команда генерации IR schema и старый прямой script path.

**keep** · Registry dependency использует diagnostics.gen-schema, а legacy script уже сообщает о снятии.

### 31 · quality

`policy-engine/tools/registry.py` · `df5d8173e0f9e4abc9847a5a4c91368a9bd5d57f`

Зона quality в taxonomy реестра CLI.

**keep** · Это устойчивая категория области инструментов, а не имя одной команды.

### 32 · diagnostics

`policy-engine/tools/registry.py` · `df5d8173e0f9e4abc9847a5a4c91368a9bd5d57f`

Категория diagnostics под quality zone.

**keep** · Категория уже отличает эти команды внутри зоны quality.

### 33 · quarantined

`policy-engine/tools/registry.py` · `df5d8173e0f9e4abc9847a5a4c91368a9bd5d57f`

Внутреннее enum имя статуса и сериализуемая строка preflight.

**keep** · Регистр имени enum и значение status принадлежат разным слоям и оба имеют потребителей.

### 34 · ObligationGraph

`policy-engine/src/polisyos/obligation_graph/_impl/models.py` · `c576e733f5eb5aaad29cb99b9a2b74a2f80a0010`

Публичная модель compiled obligation artifact.

**keep** · Candidate ledgers, bundle ledger и blocking frontier составляют артефакт графа. ObligationTriageResult не должен подменять его persisted identity.

### 35 · PolisySimulator

`policy-engine/src/polisyos/foundry/plugins/README.md` · `083902993d8ca682249fdf4a803b04b00d8d02f8`

Публичный facade plugin simulation.

**keep** · Имя используется интеграторами, а описания запуск и обучение охватывают разные вызовы фасада.

### 36 · discover_plugins()

`policy-engine/src/polisyos/foundry/plugins/README.md` · `083902993d8ca682249fdf4a803b04b00d8d02f8`

Публичный discovery API плагинов.

**keep** · Имя закреплено package export, а порядок источников является частью поведения.

### 37 · n_steps

`policy-engine/src/polisyos/foundry/plugins/api.py` · `bb9685bdb2dab57b4e6ecf4082696987098d22f5`

n_steps как вход симуляции и выходной счётчик.

**keep** · Одно имя используется для числа запрошенных шагов и числа выполненных шагов в разных типах.

### 38 · objectives

`policy-engine/src/polisyos/foundry/plugins/api.py` · `bb9685bdb2dab57b4e6ecf4082696987098d22f5`

objectives как входные цели и вычисленные значения результата.

**keep** · Одинаковый field name обозначает входное задание и выходную оценку в разных DTO.

### 39 · weights

`policy-engine/src/polisyos/foundry/plugins/economics/objectives.py` · `c8966fa5ead8349a83df72b82ece7c36b6fe97e1`

weights экономической функции цели.

**keep** · Поле задаёт коэффициенты компонентов цели и не является весом наблюдения или пользователя.

### 40 · n_agents

`policy-engine/src/polisyos/foundry/plugins/economics/state.py` · `2bb888bd85694b375119c79771a849f2e841abb5`

n_agents в создании состояния и размере target population.

**keep** · Функция создания и persisted state имеют разные временные роли одного числа.

### 41 · TrinityBundle

`policy-engine/src/polisyos/ir/trinity/contracts.py` · `882b57e5c7e09f2d5251074ba7b714cb39e6cf74`

Persisted bundle трёх IR моделей.

**keep** · Это публичный контейнер трёх полных объектов с loaders и persisted identity.

### 42 · run_phase5_artifact_preflight

`policy-engine/src/polisyos/scientist/validation/phase5_preflight.py` · `d1308fc39a0d88a95ecd0c46fa96a30f323cded9`

Preflight gate публикационной пригодности decision artifact.

**needs evidence** · Функцию используют четыре ветви публикации и публичный фасад. Условие внешнего перехода между версиями API не установлено. Временная подмена публичного имени в runtime запрещена.

### 43 · Trust posture

`policy-engine/apps/runtime-dashboard/src/shared/i18n/locales/en.json` · `6e0f0e39b92f20d8580da00300552d6afb246dca`

Назначение ссылки и заголовок реестра.

**keep** · На главной видна ссылка, на странице реестра отдельное название и ограничения. Заголовок собирает useTrustCopy с префиксом trust.

- `landing.trustPosture` · keep · en Public claim status / uk Стан публічних тверджень
- `trust.title` · keep · en Claim states and limitations / uk Стани тверджень і обмеження

### 44 · passed

`policy-engine/apps/runtime-dashboard/src/shared/i18n/locales/en.json` · `6e0f0e39b92f20d8580da00300552d6afb246dca`

Результаты двух разных проверок.

**needs evidence** · HTML parity проверена отдельным условием. В сетке виден исходный статус владельца. У ключа status.pass сетки нет установленного читателя.

- `pages.artifacts.bureaucratic.passed` · keep · en passed / uk пройдено / ru пройдено
- `shared.ui.governancePassGrid.status.pass` · needs evidence · en Check passed / uk Перевірку пройдено

### 45 · Trust View

`policy-engine/apps/runtime-dashboard/src/shared/i18n/locales/en.json` · `6e0f0e39b92f20d8580da00300552d6afb246dca`

Показ подробностей и название раздела.

**keep** · Команда показа подробностей и заголовок уже открытых сведений разделены.

- `pages.artifacts.bureaucratic.trustView` · keep · en Show evidence details / uk Показувати відомості про докази / ru Trust View
- `shared.ui.trustView.label` · keep · en Evidence details / uk Відомості про докази

### 46 · Pass

`policy-engine/apps/runtime-dashboard/src/shared/i18n/locales/en.json` · `6e0f0e39b92f20d8580da00300552d6afb246dca`

Колонка, тест и состояние критерия.

**needs evidence** · У сравнения заголовок Check, в рассказе результат Test passed. Два адреса phase33/34 не имеют установленного потребителя, общая замена недопустима.

- `pages.runs.compare.visual.passColumn` · keep · en Check / uk Перевірка
- `pages.runs.narrative.pass` · keep · en Test passed / uk Пройдено
- `phase33.stress.status.pass` · needs evidence · en Criteria met / uk Критерії виконано
- `phase34.status.pass` · needs evidence · en Criteria met / uk Критерії виконано

### 47 · Gate reasons

`policy-engine/apps/runtime-dashboard/src/shared/i18n/locales/en.json` · `6e0f0e39b92f20d8580da00300552d6afb246dca`

Видимая причина недоступности действия и её доступное имя.

**keep** · Заголовок и доступное имя объясняют один и тот же список причин недоступности действия.

- `pages.runs.report.humanDecision.gate.reasonsAria` · keep · en Reasons no action is available / uk Причини, з яких дія недоступна
- `pages.runs.report.humanDecision.gate.reasonsTitle` · keep · en Why action is unavailable / uk Чому дія недоступна

### 48 · {count, plural, one {Passed: #} other {Passed: #}}

`policy-engine/apps/runtime-dashboard/src/shared/i18n/locales/en.json` · `6e0f0e39b92f20d8580da00300552d6afb246dca`

Два количественных ключа.

**needs evidence** · Число успешных проверок передаётся в ExplainabilityCard. Сетка считает диагностические записи. Применять к ним число успешных проверок нельзя.

- `shared.ui.explainabilityCard.countPassed` · keep · en {count, plural, one {# governance check passed} other {# governance checks passed}} / uk {count, plural, one {Пройдено # контрольну перевірку} few {Пройдено # контрольні перевірки} many {Пройдено # контрольних перевірок} other {Пройдено # контрольну перевірку}}
- `shared.ui.governancePassGrid.countPassed` · needs evidence · en {count, plural, one {# check passed} other {# checks passed}} / uk {count, plural, one {Пройдено # перевірку} few {Пройдено # перевірки} many {Пройдено # перевірок} other {Пройдено # перевірку}}

### 49 · unknown

`policy-engine/src/polisyos/scientist/validation/README.md` · `34ed230ae503c7f17b7febab8d76e8c32c97efd1`

Unknown как status источника поддержки в validation.

**keep** · Unknown означает отсутствие установленного основания и отличается от отсутствующего поля или от явного not-reported.

### 50 · SupportStrength

`policy-engine/src/polisyos/scientist/validation/claim_support.py` · `5484267f3e5179f3e5519b0f660cd654c4aeca91`

Уровень силы поддержки одного claim.

**keep** · Сила поддержки отделена от readiness и publishability.

### 51 · ClaimSupportAssessment

`policy-engine/src/polisyos/scientist/validation/claim_support.py` · `5484267f3e5179f3e5519b0f660cd654c4aeca91`

Полная машиночитаемая оценка support одного claim.

**keep** · Тип описывает больше чем уровень силы отдельной поддержки.

### 52 · VerifiedLegalClaim

`policy-engine/src/polisyos/scientist/validation/policy_verified/__init__.py` · `3d3f55d770c3f8d0596210d9d25447531bf4e853`

Цитируемое правовое утверждение с document, version и anchor.

**keep** · Имя схемы v1 сохраняется. Непустое поле цитаты в предложении модели не является проверкой документа, якоря или законности. Для пользователя допустимо только указание источника с пределами проверки.

### 53 · VerifiedPolicyReport

`policy-engine/src/polisyos/scientist/validation/policy_verified/__init__.py` · `3d3f55d770c3f8d0596210d9d25447531bf4e853`

Persisted policy report содержит правовую основу, варианты и ограничения.

**keep** · Хранимый отчёт v1 объединяет основания и предположения. Актуальность и сила каждого вывода выводятся отдельно.

### 54 · VERIFIED_POLICY_REPORT_SOURCE_BASIS_ID

`policy-engine/src/polisyos/scientist/validation/policy_verified/__init__.py` · `3d3f55d770c3f8d0596210d9d25447531bf4e853`

Basis ID currentness verifier для VerifiedPolicyReport.

**needs evidence** · Есть определение и реэкспорт SOURCE_BASIS_ID. Само имя константы не подтверждает применение при сверке источников в работающем коде.

### 55 · VERIFIED_POLICY_REPORT_SOURCE_READ_PATHS

`policy-engine/src/polisyos/scientist/validation/policy_verified/__init__.py` · `3d3f55d770c3f8d0596210d9d25447531bf4e853`

Перечень state paths, читаемых producer VerifiedPolicyReport.

**keep** · Tuple является частью bound producer readset и не просто описанием документации.

### 56 · VerifiedPolicyReportCurrentness

`policy-engine/src/polisyos/scientist/validation/policy_verified/__init__.py` · `3d3f55d770c3f8d0596210d9d25447531bf4e853`

Решётка currentness статусов отчёта policy verification.

**keep** · Четыре состояния различают актуальность, устаревание, недоказанную актуальность и повреждённый артефакт.

### 57 · VerifiedPolicyReportAdmission.is_current

`policy-engine/src/polisyos/scientist/validation/policy_verified/currentness.py` · `45770d447a3156b71d3fa3dd9de2dd3229dafff3`

Свойство currentness admission результата.

**keep** · Свойство отражает одновременно exact current status и наличие report, а не возможность публикации.

### 58 · persist_policy_request_frame

`policy-engine/src/polisyos/scientist/validation/policy_verified/models.py` · `b9791b2aa5775f215e17e2517e37f537413e298e`

Сохранение модели PolicyRequestFrame в CAS.

**keep** · Это typed CAS writer конкретного owner artifact, а не общий файловый save.

### 59 · load_policy_request_frame

`policy-engine/src/polisyos/scientist/validation/policy_verified/models.py` · `b9791b2aa5775f215e17e2517e37f537413e298e`

Загрузка модели PolicyRequestFrame по typed ref.

**keep** · Функция возвращает конкретную typed модель по artifact ref.

### 60 · persist_legal_candidate_pack

`policy-engine/src/polisyos/scientist/validation/policy_verified/models.py` · `b9791b2aa5775f215e17e2517e37f537413e298e`

Сохранение набора кандидатов правового поиска.

**keep** · Имя различает поисковый набор кандидатов от проверенных source bundles.

### 61 · load_legal_candidate_pack

`policy-engine/src/polisyos/scientist/validation/policy_verified/models.py` · `b9791b2aa5775f215e17e2517e37f537413e298e`

Загрузка набора кандидатов правового поиска по typed ref.

**keep** · Функция читает owner-bound candidate pack и не превращает его в проверенный источник.

### 62 · persist_legal_source_pack

`policy-engine/src/polisyos/scientist/validation/policy_verified/models.py` · `b9791b2aa5775f215e17e2517e37f537413e298e`

Сохранение собранного набора правовых источников.

**keep** · Имя указывает на расширенный source pack для последующей проверки и drafting.

### 63 · load_legal_source_pack

`policy-engine/src/polisyos/scientist/validation/policy_verified/models.py` · `b9791b2aa5775f215e17e2517e37f537413e298e`

Загрузка набора правовых источников по typed ref.

**keep** · Функция восстанавливает exact source pack, а не candidate query pack.

### 64 · persist_source_verification_report

`policy-engine/src/polisyos/scientist/validation/policy_verified/models.py` · `b9791b2aa5775f215e17e2517e37f537413e298e`

Сохранение отчёта проверки claims по источникам.

**keep** · Typed function сообщает, что сохраняется проверочный отчёт источника.

### 65 · load_source_verification_report

`policy-engine/src/polisyos/scientist/validation/policy_verified/models.py` · `b9791b2aa5775f215e17e2517e37f537413e298e`

Загрузка SourceVerificationReport по typed ref.

**keep** · Функция читает конкретный typed audit report и сохраняет его owner profile.

### 66 · persist_policy_option_set

`policy-engine/src/polisyos/scientist/validation/policy_verified/models.py` · `b9791b2aa5775f215e17e2517e37f537413e298e`

Сохранение набора вариантов политики.

**keep** · Этот artifact сохраняет verified и hypothesis-backed варианты в раздельных коллекциях.

### 67 · load_policy_option_set

`policy-engine/src/polisyos/scientist/validation/policy_verified/models.py` · `b9791b2aa5775f215e17e2517e37f537413e298e`

Загрузка набора вариантов политики по typed ref.

**keep** · Функция восстанавливает typed set вариантов политики из owner artifact.

### 68 · persist_verified_policy_report

`policy-engine/src/polisyos/scientist/validation/policy_verified/models.py` · `b9791b2aa5775f215e17e2517e37f537413e298e`

Сохранение итогового отчёта оснований, вариантов и ограничений.

**keep** · Persisted schema FQN уже несёт этот identity и report всё равно содержит ограниченные и гипотетические поля.

### 69 · load_verified_policy_report

`policy-engine/src/polisyos/scientist/validation/policy_verified/models.py` · `b9791b2aa5775f215e17e2517e37f537413e298e`

Загрузка VerifiedPolicyReport по typed ref.

**keep** · Этот loader проверяет owner profile и возвращает exact report artifact.

### 70 · SourceAdmissionReadBudget.source_usage_established

`policy-engine/src/polisyos/scientist/validation/source_admission_port.py` · `a045babd0f1cff357a3b8605bd990f5b66ae3f70`

ReadBudget property сообщает полноту измерения transfer.

**keep** · Это свойство полноты измерения бюджета, а не утверждение что source использовался или был допущен.

### 71 · SourceAdmissionAuthority

`policy-engine/src/polisyos/scientist/validation/source_admission_port.py` · `a045babd0f1cff357a3b8605bd990f5b66ae3f70`

Opaque capability token источника admission.

**keep** · Токен создаёт границу полномочий и связан с повторной проверкой owner, verifier и issuer.

### 72 · VerifiedRegisteredMaterialization

`policy-engine/src/polisyos/scientist/validation/source_admission_port.py` · `a045babd0f1cff357a3b8605bd990f5b66ae3f70`

Opaque handle одной зарегистрированной producer materialization.

**keep** · Название относится к наблюдаемому producer relation, а не к candidate DTO или общему verified статусу.
