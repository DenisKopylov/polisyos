# Что изменилось при смене одного условия

Опыты с настоящими локальными функциями и искусственными входами. Сетевых запросов, моделей поставщика и реальных счетов здесь нет. Точка наблюдения до исправления — рабочая копия с HEAD `2bc20cba1e`. Проверены отдельные пути от задания до ответа, численной оценки, журнала и чтения опубликованной версии. Для обычного пользовательского маршрута нужен отдельный показ.

## Сколько поручений дошло до исполнителей

Три вопроса касаются финансирования, правового основания и результата для семьи. Условная цена каждого 0,02. Сравнивал фактически вызванных исполнителей, выданные результаты, пропуски, победителей и предупреждения.

| Меняется один вход | Результат до правки | Что должно происходить |
|---|---|---|
| 0,06 и три разных ID | Три вызова, три результата | Все сохранились |
| 0,03 вместо 0,06 | Один вызов, два явных пропуска, техническое `ok` | Пропуски сохраняются, полнота дела требует отдельной проверки |
| 0,01 | Нет вызовов, три пропуска, `fail` | Пустой набор не побеждает |
| При 0,06 имена `a, a, a__2` | Второе задание автоматически названо как третье. Остались первое и третье. Нет пропусков в отчёте, `ok` | Отказать до вызова и резерва. Переименование не определяет, какую зависимость имел в виду автор |

## Может ли другой ответ разрешить следующий шаг

Для обычной зависимости второй исполнитель приступает после успеха первого. При самозависимости первого исходный координатор отбрасывал ребро и исполнял обе работы. В следующем опыте первый исполнитель вернул чужой идентификатор. Реестр переписал его на ожидаемый. Второй приступил к работе. В обоих случаях был получен `ok`. Цикл должен быть виден. Чужой ответ должен остановить зависимую ветку и остаться ошибкой в истории.

## Меняет ли наблюдение дальнейшую работу

Вымышленный маршрут H нужен для поездки к 22 часам. Настоящий `run_tool_loop` передаёт результат первого инструмента клиенту. Один клиент выбирает второй вызов в зависимости от времени последнего рейса. Второй клиент выдаёт заранее заданный ответ. Сохранённые результаты обоих инструментов перечитываются через заново открытое файловое хранилище.

| Клиент | Последний рейс в 20 | Последний рейс в 24 | Шагов в каждом случае |
|---|---|---|---|
| Учитывает расписание | Предлагает продлить | Сохраняет | 3 |
| Фиксированный | Сохраняет | Сохраняет | 3 |

Факт доставки наблюдения подтверждён. Смысловое использование обнаруживается при сравнении следующего аргумента и вывода между двумя прогонами. Оба ответа остаются предложениями. Из этого опыта нельзя заключить, как часто реальная модель замечает изменение или правильно трактует расписание.

## Что изменилось при повторе

Повторял на тех же трёх задачах и с теми же ответами обработчиков. Локальная проверка не включала оплату услуг моделей.

| Условие | Поведение после исправления |
|---|---|
| Набор ID `a, a, a__2` | Отказ до первого расхода. Вопрос больше не исчезает при автоматическом переименовании. |
| Исполнитель возвращает ID другого задания | Возврат отклоняется. Зависимый исполнитель не вызван. |
| Замкнутая зависимость | Ошибка графа видна. Внешняя задача в этом цикле не запускалась. |
| Денег хватает только на одного | Один ответ и два именованных пропуска. Технический успех отдельного исполнителя не устанавливает полноту решения. |

Отдельно проверил, что делает обновление данных. При изменении известного источника механизм нашёл зависимое утверждение `claim_1`. Попытка сообщить о замене только по новому, ещё не связанному идентификатору получила отказ. Это правильная защита от произвольной подмены, но для автономного поиска нужен переход от нового наблюдения к ранее неизвестной связи. Проверить подписанное исправление, неявное переименование и независимый одноимённый источник. Неизвестная связь может породить вопрос, подтверждённая — открыть прежний вывод на пересмотр.

## Два разных результата одного численного опыта

**Кого измеряем.** В примере с семью наблюдениями от группы нужно убрать долю, которая меньше одного участника. Целочисленное округление уничтожало эту разницу и давало нулевую ширину. После исправления обе границы учитывают долю крайнего наблюдения. Исполнитель отделяет ограничение для всей совокупности от условной оценки для людей, которые наблюдались бы в обоих случаях. В нормированном примере при явно заявленном диапазоне от 0 до 1 границы для всей группы равны ±4/7, а для условной группы при допущениях ±0,125. Изменение заполнителя на месте ненаблюдаемого значения не влияет на границы.

**Как сравниваем вычисления.** Раньше начальное число 7 с повтором 1 и следующий шаг с числом 8 и повтором 0 давали один поток. Теперь диапазон на шаг зависит от реального числа повторов выбранного способа расчёта. Варианты внутри одного сравнения могут по замыслу использовать общую случайность. Проверка также прочитала старый сохранённый расчёт, который по новому правилу нельзя выдать за текущий.

**В каком смысле результат устойчив.** Плацебо сравнивают с нулём, а проверку сохранения эффекта — с исходным значением. При одном проверенном виде из четырёх подтверждена только четверть покрытия. Четыре копии одной строки не дают четырёх проверок. Хорошая воспроизводимость вычисления по заданным допускам сама по себе не устанавливает, что выбраны обоснованные допуски.

## Действующая ссылка и история

В двух запусках с назначенным источником сведений изменил основание до плановой даты. Старая версия по точному ID показывала требование пересмотра, но текущая ссылка всё ещё возвращала её с кодом 200. После исправления текущая ссылка даёт 404, историческая версия с подлинной подписью остаётся доступной. Контрольная ссылка другой записи продолжает работать. Проверка относится к конфигурации с подключённым наблюдением. Включение источника для конкретной организации и подтверждение устранения причины после нового рассмотрения остаются отдельными задачами.

## Как допущение превращалось в разрешение

**Границы показателя.** Для одного набора данных с пропусками обычный исполнитель без объявления диапазона сохранял те же границы эффекта, что и при явном диапазоне от 0 до 1. Теперь без диапазона получаем объяснимый отказ без записи расчёта. При диапазоне от 0 до 1 запись содержит интервал от −0,375 до 0,875, а при диапазоне от −2 до 3 он расширяется до значений от −2,875 до 3,375. Различие видно после чтения результата из хранилища. В предыдущем примере с семью наблюдениями были другие данные.

**Видимость результата.** Один отчёт читают как напрямую из расчёта, так и через карточку решения. Оба пути в журнал утверждений используют общую проверку. Несостоявшийся расчёт, отсутствие проверяемых оснований и реально не пройденная проверка требуют разных объяснений. Старого флага успешности самого по себе недостаточно.

**Доверие к отбору.** Пять одинаковых оценок на каждой из двух стадий ничего не говорят о сохранении порядка вариантов. Система оставляет коэффициент неопределённым и запрещает продвижение даже при успешной контрольной задаче. Если пять пар оценок меняются в одном порядке, коэффициент равен единице и контроль проходит. Это проверка конкретного противоречия. Качество отбора на реальных политических решениях предстоит измерить отдельно.

Малые журналы в рабочем плане — `11/stand2-support-before142.log.gz`, `11/stand2-support-after143.log.gz`, `11/stand2-ledger-before141.log.gz`, `11/stand2-claim145.log.gz`. Последний набор дал 302 успешные проверки, три проверки с дополнительными библиотеками пропущены.

## Повторение

Каждый блок самодостаточен. Запускать отдельно из `policy-engine` в подготовленном окружении проекта под контролем свободного места, с `PYTHONPATH=src:.`, `POLISYOS_LLM_SIMULATION_MODE=1` и `HF_HUB_OFFLINE=1`, через `.venv/bin/python -B -`. Для исторических цифр использовать указанный выше срез отдельно. Рабочую ветку не переключать. Малые исходные журналы находятся в `11/stand2-research-agents101.log.gz`, `11/stand2-research-agents102.log.gz`, `11/stand2-research-tools103.log.gz` в папке рабочего плана. Автоматические регрессии расположены в `tests/unit/scientist/agent/test_supervisor.py`.

### Покрытие и цена

```python
import asyncio, json
from decimal import Decimal
from polisyos.scientist.agent.supervisor import ScientistSupervisorAgent, ScientistSupervisorConfig
from polisyos.scientist.agent.workers import (
    WorkerBudgetHints, WorkerTaskEnvelope, WorkerTaskResult, build_worker_tool_registry
)

async def run(ids, cap):
    entered = []
    async def work(task):
        entered.append([task.task_id, task.objective])
        return WorkerTaskResult(task_id=task.task_id, worker_name=task.worker_name,
                                output_text=task.objective, confidence=0.6)
    agent = ScientistSupervisorAgent(
        build_worker_tool_registry({"check": work}),
        config=ScientistSupervisorConfig(max_total_budget_usd=Decimal(cap),
                                          max_total_workers=4, max_parallel_workers=1))
    name = ["funding", "legal scope", "household effect"]
    jobs = [WorkerTaskEnvelope(task_id=i, worker_name="check", objective=name[n],
             budget_hints=WorkerBudgetHints(max_cost_usd=Decimal("0.02")))
            for n, i in enumerate(ids)]
    try:
        res = await agent.run(jobs, objective="Compare three separate claims", run_id="toy")
    except Exception as exc:
        return dict(ids=ids, cap=cap, entered=entered, error=str(exc)[:150])
    return dict(ids=ids, cap=cap, entered=entered, status=res.status,
                results=[(r.task_id,r.output_text,r.success) for r in res.worker_results],
                skipped=res.skipped_task_ids, warnings=res.warnings, winners=res.winner_task_ids)

for ids, cap in [(["a", "b", "c"], "0.06"), (["a", "b", "c"], "0.03"),
                 (["a", "b", "c"], "0.01"), (["a", "a", "a__2"], "0.06")]:
    print(json.dumps(asyncio.run(run(ids, cap)), sort_keys=True))
```

### Связь и идентичность

```python
import asyncio, json
from decimal import Decimal
from polisyos.scientist.agent.supervisor import ScientistSupervisorAgent, ScientistSupervisorConfig
from polisyos.scientist.agent.workers import (
    WorkerBudgetHints, WorkerTaskEnvelope, WorkerTaskResult, build_worker_tool_registry
)

async def run(ids, variant):
    cap = '0.10'
    entered = []
    async def work(task):
        entered.append([task.task_id, task.objective])
        return WorkerTaskResult(task_id=("wrong" if variant == "foreign" and task.task_id=="a" else task.task_id), worker_name=task.worker_name,
                                output_text=task.objective, confidence=0.6)
    agent = ScientistSupervisorAgent(
        build_worker_tool_registry({"check": work}),
        config=ScientistSupervisorConfig(max_total_budget_usd=Decimal(cap),
                                          max_total_workers=4, max_parallel_workers=1))
    name = ["funding", "legal scope", "household effect"]
    jobs = [WorkerTaskEnvelope(task_id=i, worker_name="check", objective=name[n], depends_on_task_ids=(["a"] if (n==1 and variant in {"foreign","dependent"}) or (n==0 and variant=="self") else []),
             budget_hints=WorkerBudgetHints(max_cost_usd=Decimal("0.02")))
            for n, i in enumerate(ids)]
    try:
        res = await agent.run(jobs, objective="Compare three separate claims", run_id="toy")
    except Exception as exc:
        return dict(ids=ids, cap=cap, entered=entered, error=str(exc)[:150])
    return dict(ids=ids, cap=cap, entered=entered, status=res.status,
                results=[(r.task_id,r.output_text,r.success) for r in res.worker_results],
                skipped=res.skipped_task_ids, warnings=res.warnings, winners=res.winner_task_ids)

for ids, cap in [(["a","b"],"dependent"),(["a","b"],"self"), (["a","b"],"foreign")]:
    print(cap)
    print(json.dumps(asyncio.run(run(ids, cap)), sort_keys=True))
```

### Ответ инструмента

```python
import json, asyncio, tempfile
from pathlib import Path
from tests.unit.scientist.agent.tools.test_tool_loop import MockResponse as R, MockToolCallAttr as Call, ToolRegistry, ToolDefinition, run_tool_loop, FileSystemCAS, load_tool_execution_artifact
async def trial(hour, responsive):
    with tempfile.TemporaryDirectory() as root:
        reg = ToolRegistry()
        def add(key, arg, fn):
            reg.register(ToolDefinition(name=key, description=key, parameters={
                "type":"object","properties":{arg:{"type":"string"}}, "required":[arg]}),fn)
        add("schedule_lookup","route", lambda route: {"route":route, "last_hour":hour})
        add("check_option","path", lambda path: {"choice":path})
        class Observer:
            step = 0
            async def generate(self, **args):
                self.step += 1
                if self.step == 1:
                    return R(tool_calls=[Call("read","schedule_lookup",{"route":"H"})])
                obs = args['messages'][-1]
                assert obs["role"] == "tool"
                data = json.loads(obs["content"])
                if self.step == 2:
                    option = "extend" if responsive and data['last_hour'] < 22 else "maintain"
                    return R(tool_calls=[Call("compare","check_option",{"path":option})])
                return R(content="candidate:"+data["choice"])
        store=FileSystemCAS(Path(root)/"cas")
        result=await run_tool_loop(client=Observer(),system="Read timetable first.",user="Test access to the hospital at 22:00.",
                  tool_registry=reg,run_id="synthetic",result_store=store,max_iterations=3)
        assert len(result.tool_calls_made)==2
        rows=[load_tool_execution_artifact(FileSystemCAS(Path(root)/"cas"),t.output_ref) for t in result.tool_calls_made]
        assert rows[0].result=={"route":"H","last_hour":hour}
        assert result.content=="candidate:"+rows[1].result["choice"]
        assert not result.scientific_converged
        print(json.dumps(dict(responsive=responsive,observation=rows[0].result,
                              next_read=rows[1].result,output=result.content,steps=result.iterations)))
        return result.content

for responsive in [True,False]:
    pair = [asyncio.run(trial(h,responsive)) for h in (20,24)]
    assert (pair[0]!=pair[1])==responsive
```
