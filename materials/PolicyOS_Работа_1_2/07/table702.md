# Отчёт и доступное действие

07.02 · 32d0beee7f60b9e7cf0c2610f8015b41b756cf38 · 0037, исправление №688, строка данных 4 в 0009. Входы 1341 и 1374.

Запрос GET /api/v1/debug/runs/R_debug_governance_presence/governance. Источник — объект debug. Проверены report_ref.artifact_id и kind, report_kind, fallback_from_decision_packet и issue_summary. Для подтверждённого нуля нужны сведения из отчёта. При неизвестной важности замечания ноль не установлен.

| Условие и значение | Состояние / источник | Видимая и доступная подпись EN | Видимая и доступная подпись UK | Действие |
|---|---|---|---|---|
| Отчёта нет, число неизвестно | unknown / unavailable | The report is unavailable. It is unknown whether anything blocks the decision. | Звіт недоступний. Невідомо, чи є перешкоди для рішення. | Читать. У статуса нет кнопки одобрения или публикации. |
| Отчёт есть, blocker_count = 0 | no_blockers_reported / report | The report lists no blocking issues. | У звіті зазначено, що перешкод для рішення немає. | Читать. У статуса нет кнопки одобрения или публикации. |
| Отчёт есть, blocker_count = 1 | blocked / report | Blocking issues in the report · 1 | Перешкоди для рішення у звіті · 1 | Читать. У статуса нет кнопки одобрения или публикации. |

Статус с ролью status использует один текст для aria-label и экрана. На обоих примерах с отчётом verdict остаётся needs_revision. Число препятствий не меняет права. Для вкладки требуется runs.review. Для отправки решения есть отдельные права, доступный вариант и проверка состояния.

У резервной записи из пакета свой источник packet_fallback. Из неё можно узнать о препятствии. Отсутствие числа либо ноль не гарантируют, что в отчёте нет препятствий.

В каждом языковом переключении проверены тот же объект и те же доступные действия. В тесте интерфейса одна метка same-report. В реальном хранилище изменение содержимого отчёта меняет его идентификатор. В обоих случаях использован один run_id. Маршрут API и отображение проверены порознь. Сквозной путь и снимки относятся к 07.14. Читательское исследование относится к блоку 31.

Русский язык обслуживает прежний HTML-экспорт. Этого экрана и этих трёх строк в нём нет. Все ключи со старыми координатами, ID и переводами перечислены в wordSurfaceC.gz.

## Привязки к выполненным тестам

- tests/unit/runtime/http/test_debug_api.py::test_governance_summary_requires_an_observed_count[absent-None-canonical-None-None-None] → panels.governance.blockerStatus.reportUnavailable · —
- tests/unit/runtime/http/test_debug_api.py::test_governance_summary_requires_an_observed_count[report-report4-canonical-0-0-needs_revision] → panels.governance.blockerStatus.noBlockersReported · sha256:b501df97385d4cd3cc6fab0b8f2a349b3104511a918783e81d510eea7c11e075
- tests/unit/runtime/http/test_debug_api.py::test_governance_summary_requires_an_observed_count[report-report5-canonical-1-0-needs_revision] → panels.governance.blockerStatus.blocked · sha256:0fafafe3074efcad10222406fa5504a23305fab73250ed183aa900fe51fd934b

Вкладка и отчёт показывают одно состояние. Реальные команды проверены отдельно в HumanDecisionGate и AcquisitionApprovalFlow. Код ошибки доступен в технических подробностях. Смена подписи не снимает authoritative_for или may_not_use_for.
