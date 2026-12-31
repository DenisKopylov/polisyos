"""Build a local PolicyOS research reader from Markdown, without network access."""
import os
import shutil
import sys
import tempfile
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urldefrag, urlsplit
import markdown

Q = Path(__file__).resolve().parent
R = Path(sys.argv[1]).resolve(strict=True)
OUT = R / "Исследование PolicyOS.html"
def guard():
    if (R / 'Подготовка-2/.stop-local').exists() or shutil.disk_usage(R).free < 3*1024**3:
        raise SystemExit(94)
guard()
groups = {
  "places": [
    "Город и местное сообщество",
    "Голосование и объект в Нью-Йорке",
    "Аэродром Уисли и право застройки",
    "Амстердам и вечерний автобус к больнице",
    "Кламат, права на воду и засуха",
    "Лос-Анджелес и доступ к жилью"
  ],
  "federal": [
    "Национальная и региональная политика",
    "США и списание студенческих долгов",
    "Канада, Онтарио и жилищная помощь",
    "Британский город Грантем и обновление центра",
    "Германия и нагрузка при реформе жилищных пособий",
    "Индия и первый взнос за жильё"
  ],
  "institutions": [
    "Где исполнение меняет результат",
    "Гана и доступность родильного отделения",
    "Бразилия, единый реестр и помощь семьям",
    "Украина и восстановление лицея",
    "Кения, Кисуму и поступление средств",
    "Южная Корея и внедрение сорта риса"
  ],
  "global": [
    "Международные решения",
    "ЕС и одноразовый пластик",
    "Бразилия и климатические обязательства",
    "Самоа и финансирование устойчивости",
    "Вода на границе США и Мексики",
    "Бангладеш и координация гуманитарной помощи"
  ],
  "strategy": [
    "Стратегическое управление",
    "Инновационные программы и остановка проектов",
    "Водная стратегия Нидерландов",
    "Среднесрочный бюджет и распределение выгод",
    "Местные кадры и пропускная способность",
    "Срок чрезвычайных полномочий"
  ],
  "decisions": [
    "Как сравнивать альтернативы",
    "Калифорния и конкурирующие теории проблемы",
    "Сценарий пандемии и реакция на предупреждение",
    "Завершение программы и перенос издержек",
    "Арканзас и цена обязательной отчётности"
  ],
  "equity": [
    "Права, доступ и возражения",
    "Австралия и годовой доход в расчёте долга",
    "Нидерланды и пособия по уходу за детьми",
    "Коллективное согласие и контроль данных",
    "Британия и невидимый спрос на услуги"
  ],
  "causal": [
    "Причинный анализ",
    "Последствия для соседних территорий",
    "Перенос оценки между группами",
    "Наблюдение и адаптивная проверка",
    "Пакет мер, адаптация и равновесие",
    "Цена дополнительных данных и задержки"
  ],
  "product": [
    "Что поддерживает PolicyOS",
    "От описания пакета к совместной симуляции",
    "Цель, действия и пересмотр портфеля",
    "Нормы разных территорий и времени",
    "Получение и допуск данных",
    "Бюджет, распределение и возможность исполнения",
    "Возражения и наблюдение после решения"
  ],
  "agency": [
    "Управление исполнителями",
    "От запроса к формальной задаче",
    "Дочерняя работа и её идентичность",
    "Очереди, общий бюджет и восстановление",
    "Использование ответа инструмента",
    "Критика, пересмотр и остановка",
    "Память и срок действия опыта"
  ],
  "boundaries": [
    "Где пока нужен оператор",
    "Два дела через Гонку",
    "Программа испытаний и границы проверенного",
    "Ручная работа в интерфейсе",
    "Возобновление и неизвестное списание"
  ],
  "science": [
    "Исследования агентных систем",
    "Когда команда оправдывает затраты",
    "Автоматическое разделение работы",
    "Независимая проверка и разногласия",
    "Длинный горизонт и память",
    "Надёжность действий и оценки"
  ],
  "runtime": [
    "Варианты инфраструктуры",
    "Долгоживущие процессы",
    "Динамический граф работы агентов",
    "Распределённые вычисления",
    "Протоколы внешних вызовов",
    "Наблюдаемость и оценка"
  ],
  "methods": [
    "Прикладные открытые системы",
    "Налоги и микросимуляция",
    "Действие права во времени",
    "Устойчивый выбор при многих целях",
    "Статистические определения и происхождение",
    "Гражданское участие"
  ],
  "operations": [
    "Организация реальной работы",
    "Предписанный и наблюдаемый процесс",
    "Планирование и события",
    "Распределение дефицитных ресурсов",
    "Гражданская ассамблея Ирландии"
  ]
}
groups.update({
 "legit": [
  "Участие и власть",
  "Кто принимает бюджет",
  "Меньшинство и правила",
  "Совместное управление",
  "Судебный пересмотр",
  "Конфликт предпочтений"
 ],
 "delivery": [
  "Фактическое исполнение",
  "Срыв контракта",
  "Скрытая очередь",
  "Возврат гранта",
  "Нехватка работников",
  "Несовпадение реестров"
 ],
 "horizon": [
  "Долгий горизонт",
  "Защита от наводнения",
  "Сбывшиеся предупреждения",
  "Долгие обязательства",
  "Пенсионные когорты",
  "Ремонт плотины"
 ],
 "economy": [
  "Рыночные связи",
  "Конкуренция субсидий",
  "Льготы и равновесие",
  "Плата за перегруженность",
  "Межотраслевые связи",
  "Перенос выбросов"
 ],
 "learning": [
  "Причинные выводы",
  "Разрыв на пороге",
  "Меры вводят в разное время",
  "Перенос при неполных данных",
  "Выбор целевой группы",
  "Последовательные решения"
 ],
 "measure": [
  "Качество измерений",
  "Малые территории",
  "Пересмотр рядов",
  "Скрытые значения",
  "Смена границ",
  "Ошибки связывания"
 ],
 "agentscale": [
  "Команда и опыт",
  "Подбор исполнителей",
  "Перестройка плана",
  "Общая рабочая память",
  "Сжатие контекста",
  "Отзыв неудачного навыка"
 ],
 "evals": [
  "Оценка агентов",
  "Проверка состояния",
  "Имитация пользователя",
  "Уточняющий вопрос",
  "Незнакомые инструменты",
  "Ошибки оценщика"
 ],
 "substrate": [
  "Исполнение и данные",
  "Частичный пересчёт",
  "Восстановление",
  "Справедливая очередь",
  "Ветви и снимки",
  "Происхождение утверждения"
 ],
 "simworld": [
  "Совместная модель",
  "Сведение симуляторов",
  "Проверка поведения",
  "Баланс запасов",
  "Несовместимые требования",
  "Приближённый расчёт"
 ],
 "lawtime": [
  "Применимость нормы",
  "Исключения",
  "Равноаутентичные тексты",
  "Признание квалификации",
  "Конец временной льготы",
  "Масштаб пересмотра"
 ],
 "diffusion": [
  "Изменившееся поведение",
  "Неформальная экономика",
  "Подмена цели",
  "Знание о праве",
  "Перенос между городами",
  "Неоплаченный уход"
 ],
 "revision": [
  "Изменение основания",
  "Новое после пустого поиска",
  "Согласованность разных версий",
  "Запасной исполнитель",
  "Исключение на другой странице",
  "Многоязычный поиск"
 ],
 "resolution": [
  "Масштаб вывода",
  "Потеря связей при укрупнении",
  "Границы индивидуального вреда",
  "Связанные шоки",
  "Ранний признак и дальний эффект",
  "Право и дата выплаты"
 ],
 "twins": [
  "Похожие цифры",
  "Торги без победителя",
  "Пересмотр условия выплаты",
  "Невидимая очередь",
  "Округ до и после изменения",
  "Ответные тарифы"
 ],
 "tradeoffs": [
  "Цена следующего шага",
  "Рынок реагирует на прогноз",
  "Дорогая срочная проверка",
  "Остановка сбора данных",
  "Истёкшее окно решения",
  "Поиск новых мер"
 ],
 "adapting": [
  "Устойчивость",
  "Руанда и земельные работы",
  "Бразилия и сельское хозяйство",
  "Белиз и море",
  "Марокко и водосбор",
  "Использование вод Меконга"
 ],
 "capacity": [
  "Сеть и доступ",
  "Вьетнам и передача энергии",
  "Транспорт Мумбаи",
  "Отходы Ташкента",
  "Водоснабжение Нигерии",
  "Дороги и водоотвод Белиза"
 ],
 "social": [
  "Результат для человека",
  "Питание в Непале",
  "Образование в Лаосе",
  "Здравоохранение в Македонии",
  "Предприятия Гвинеи",
  "Земля в Индонезии"
 ],
 "selection": [
  "Выбор при дефиците",
  "Обучение на прошлых назначениях",
  "Пакеты заданий",
  "Порядок возражений",
  "Смещение проверенной выборки",
  "Новая экспертиза"
 ],
 "designlab": [
  "Изобретение новых мер",
  "Стратегические ответы",
  "Испытания с людьми",
  "Аналогии между областями",
  "Расширение множества вариантов",
  "Отмена действующих правил"
 ],
 "federation": [
  "Уровни власти",
  "Кантоны Швейцарии",
  "Директивы ЕС",
  "Самоуправление в США",
  "Местный бюджет Индии",
  "Поддержка занятости"
 ],
 "resilience": [
  "Восстановление системы",
  "Вода и энергетика",
  "Отопление и доступность",
  "Транспорт при сбое",
  "Общий подрядчик",
  "Продовольственный резерв"
 ],
 "persons": [
  "Кого считают",
  "Связывание записей",
  "Состав домохозяйства",
  "Жители и приезжие",
  "Синтетическое население",
  "Неучтённые группы"
 ],
 "verification": [
  "Проверка расчётов",
  "Разные движки",
  "Расхождение с миром",
  "Случайность и пары",
  "Пропущенные регрессии",
  "Неполная история событий"
 ],
 "broker": [
  "Получение знаний",
  "Согласование значений",
  "Единицы и дефляторы",
  "Таблицы и сноски",
  "Исправление публикаций",
  "Права на производные данные"
 ],
 "service": [
  "Работа с пользователем",
  "Уточнение цели",
  "Реакция на описание",
  "Оспаривание",
  "Перевод ограничений",
  "Уровни подробности"
 ],
 "structure": [
  "Причинная структура",
  "Несколько ориентаций связей",
  "Ненаблюдаемые причины",
  "Разногласия экспертов",
  "Циклы и равновесие",
  "От пилота к масштабу"
 ],
 "coordination": [
  "Согласование программ",
  "Земля и инфраструктура",
  "Инфляция и предел долга",
  "Двойной учёт финансирования",
  "Совместные бюджеты",
  "Контракт за результат"
 ],
 "scope": [
  "Границы последствий",
  "Решение по двум участкам",
  "Обещание расследования",
  "Приостановка и задержка",
  "Действие нормы во времени",
  "Новый поставщик"
 ],
 "networks": [
  "Зависимые риски",
  "Кого затронул переезд",
  "Общая мощность",
  "Интервалы для групп",
  "Минимальный уровень услуг",
  "Несогласованные сроки"
 ],
 "programs": [
  "Стыковка инструментов",
  "Налоги и пособия",
  "Транспорт и стоимость земли",
  "Энергия и доступность",
  "Распределение воды",
  "Бюджет во времени"
 ],
 "decisions2": [
  "Следующий вопрос",
  "Поиск опровержения",
  "Повторная самооценка",
  "Ценность знания причины",
  "Очередь экспертизы",
  "Независимость оценки"
 ],
 "agentcode": [
  "Сравнение оркестраторов",
  "LangGraph",
  "Agents SDK и smolagents",
  "Temporal и Restate",
  "DSPy и TextGrad",
  "AutoGen и PydanticAI"
 ],
 "modelcode": [
  "Библиотеки моделирования",
  "DoWhy и EconML",
  "Временные ряды",
  "Идентифицируемость",
  "Устойчивый выбор",
  "Порядок моделирования"
 ],
 "deliberation": [
  "Совместный выбор",
  "Местная координация",
  "Позиция меньшинства",
  "Совместная модель",
  "Необратимый ущерб",
  "Будущие поколения"
 ],
 "silence": [
  "Значение молчания",
  "Разрешение во Франции",
  "Уведомление в Колумбии",
  "Полнота каналов"
 ],
 "substitution": [
  "Дополнительность расходов",
  "Школы США",
  "Фонды ЕС",
  "Медицинская помощь"
 ],
 "successor": [
  "Смена ответственного",
  "Раздел муниципалитета",
  "Функции федерального органа",
  "Уход международной миссии"
 ],
 "retrieval": [
  "Два маршрута проверки",
  "Меконг по каталогу",
  "Меконг по тезисам",
  "Restart по каталогу",
  "Restart по тезисам",
  "Бразилия по каталогу",
  "Бразилия по тезисам"
 ],
 "estimands": [
  "Что измеряет оценка",
  "Участие в программе",
  "Смещение отбора",
  "Плацебо в политике"
 ],
 "collision": [
  "Проверки между делами",
  "Транспорт и электросеть",
  "Согласование резервов",
  "Жалобы и исполнение",
  "Снятие утверждения"
 ]
})
reviews = {
    "assembly":"Как выбрать устройство команды",
    "counterexample":"Какие предполагаемые пробелы опровергает код",
    "multilevel":"Полномочия организаций и причинная связь",
    "democracy":"Возражения, интересы и пересмотр",
    "identification":"Как не переоценить эффект пакета",
    "integration":"Когда оправдан внешний компонент",
}
reviews.update({
 "population": "Кого охватывает оценка",
 "composition": "Совместный расчёт большой политики",
 "institutions": "Полномочия, обещание и пересмотр",
 "sequential": "Нужные исполнители и цена ошибки",
 "adaptation": "Автономность и новые факты",
 "interop": "Совместимость расчётов",
 "legitimacy": "Право и возражение",
 "sampling": "Критика отбора источников",
 "omissions": "Неучтённые процессы"
})
pages = [
    ("start", "Выводы", "Как перепроектировать процесс", R/"Исследование процессов и агентов.md"),
    ("roadmap", "Выводы","Работы и проверка результата", R/"Проверки по всему плану.md"),
    ("observations", "Выводы","Локальные эксперименты", Q/"observations.md"),
]
for label,title,rel in [["worldbank","Всемирный банк и четыре стадии одного проекта","wb-report.md"],["government","Британский каталог исследований","uk-catalog/report.md"],["brazil","Палата депутатов Бразилии","br-catalog/report.md"],["cycles","Решения после встречных проверок","synthesis.md"],["methodsreview","Правила встречного поиска","retrieval-method.md"],["wbpairs","Парные документы проектов","wb-paired.md"],["ukpairs","Похожие публикации","uk-catalog/paired.md"],["ukreview","Сверка всех 24 пар по отчётам","uk-review.md"],["quiet","Как выбирать проверку без уведомления","quiet.md"],["audience","Как публикация меняет поведение","audience.md"],["upr","Частичная поддержка и история 302 позиций","upr.md"],["paris","Бюджет Парижа и 5 518 работ","paris/report.md"],["petitions","52 031 петиция и решения парламента","petitions/report.md"],["brpairs","Что означает глагол в досье","br-catalog/paired.md"],["blind","Слепая проверка поиска по восьми отчётам","wb-retrieval.md"]]:
    pages.append((label,'Исследования и проверка источников',title,Q/rel))
for name, title in reviews.items():
    pages.append(("review-"+name,"Независимая проверка",title,Q/("review-"+name+".md")))
for group, titles in groups.items():
    for i, title in enumerate(titles):
        code = f"{group}-{i:02d}"
        pages.append((code, titles[0],title if i else "Итог · "+title,Q/(code+".md")))
extension_groups = {
    "meaning": "Как читать решение и его пределы",
    "charts": "Графики и проверка чисел",
    "motion": "Движение и изменение статуса",
    "visual": "Визуальная система рабочих экранов",
    "inclusion": "Языки, доступность и возражения",
    "studio": "Совместная разработка политики",
    "flight": "Управление работой агентов",
    "frontiers": "Слепые зоны при публикации и наблюдении",
    "transfer": "Проверка понимания при передаче",
    "remedy": "Исправление прошлых последствий",
    "continuity": "Непрерывность услуги при споре ведомств",
    "anticipation": "Реакция на будущее правило",
    "autonomy": "Проверка автономности без скрытого оператора",
    "refute": "Когда один результат опровергает другой",
    "appeal": "Жалоба и её последствия для вывода",
    "vintage": "Выбор редакции статистики",
    "voice": "Местный опыт и пределы переноса",
    "agenda": "Кто формулирует исходную задачу",
    "sunset": "Завершение и замена программы",
    "returnloop": "Завершение поручения и возврат к работе",
    "clearing": "Платёж, долг и возможность начать услугу",
    "fragments": "Пределы вывода в отрывке и копии",
    "communities": "Границы группы и сохранение вывода",
    "veto": "Отказ, право вето и коллективный выбор",
    "versions": "Назначение меры и фактическое воздействие",
    "interruption": "Прерванное обновление и восстановление работы",
    "threshold": "Когда сама мера меняет способ наблюдения",
    "adoption": "Какие готовые компоненты выдерживают проверку",
    "hiddenwork": "Сколько ручной работы остаётся за кадром"
}
pages.insert(1, ('experience','Выводы','Экран решения и работа с ним',Q/'experience.md'))
pages.insert(2, ('sequence','Выводы','Очередь, спор о деньгах и будущие правила',Q/'sequence.md'))
pages.insert(3, ('followup','Выводы','Решения после повторной проверки',Q/'followup.md'))
research=Q/'interactions'
import re
seen=set()
for code,label in extension_groups.items():
    assert code not in groups
    fs=sorted(research.glob(code+'-[0-9][0-9].md'))
    assert len(fs)>=2 and len(fs)<=100 and not seen.intersection(fs),code
    seen.update(fs)
    titles=[label]
    for j,f in enumerate(fs):
        key=f'{code}-{j:02d}'
        assert f.stem==key and f.resolve()==f, f
        first=f.read_text().splitlines()[0]
        assert first.startswith('# ') and len(first)>6,(f,first)
        title=first[2:].replace('`','').strip()
        title=re.sub(r'^(?:candidate research|candidate synthesis|study)\s*[:—–-]\s*','',title,flags=re.I)
        if j:
            titles.append(title)
        pages.append((key,label,title if j else 'Итог · '+label,f))
    groups[code]=titles
assert seen==set(research.glob('*-[0-9][0-9].md'))
pages[1:1]=[
    ('laboratory','Выводы','Что изменит выбор · пять опытов',Q/'laboratory.md'),
    ('ahead','Выводы','Дальнейшие задачи и решение по каждому опыту',R/'Исследовательские задачи.md'),
    ('ati','Выводы','Канада · когда держатель не нашёл запись',Q/'ati/report.md'),
    ('siop','Выводы','Бразилия · когда изменилась цель программы',Q/'siop/report.md'),
    ('pq','Выводы','Великобритания · один ответ и несколько задач',Q/'pq-report.md'),
    ('ospo','Выводы','США · смена спутника и непрерывность наблюдений',Q/'ospo-report.md'),
    ('fda','Выводы','США · одно событие и разные решения по позициям',Q/'fda-report.md'),
    ('aqs','Выводы','США · можно ли исключить 20 апреля из расчёта',Q/'aqs-report.md'),
    ('conitec','Выводы','Бразилия · что теряется при объединении решений',Q/'conitec-report.md'),
    ('jp','Выводы','Япония · какие местные предложения исчезнут из анализа',Q/'jp-report.md'),
    ('fr','Выводы','США · по каким вопросам ещё можно высказаться',Q/'fr-report.md'),
    ('ieg','Выводы','Эфиопия · какой вывод заменяет новая оценка',Q/'ieg-report.md'),
    ('pins','Выводы','Англия · разные решения по связанным делам',Q/'pins/report.md'),
    ('italy','Выводы','Италия · что переживает отмену нормы',Q/'normattiva/report.md'),
    ('assembly','Выводы','Франция · один ответ на разные вопросы',Q/'assembly/report.md'),
    ('oig','Выводы','США · когда закрытие не означает исполнения',Q/'oig/report.md'),
]
import json
new_labels=json.loads((Q/'horizons/topics.json').read_text())
research=Q/'horizons'
for code,label in new_labels.items():
    slug='h-'+code if code in groups else code
    fs=sorted(research.glob(code+'-[0-9][0-9].md'))
    if not fs or fs[0].stem!=code+'-00':continue
    assert len(fs)>=8 and len(fs)<=100 and not seen.intersection(fs),code
    seen.update(fs)
    titles=[label]
    for j,f in enumerate(fs):
        key=f'{code}-{j:02d}'
        assert f.stem==key and f.resolve()==f, f
        first=f.read_text().splitlines()[0]
        assert first.startswith('# ') and len(first)>6,(f,first)
        title=first[2:].replace('`','').strip()
        title=re.sub(r'^(?:candidate research|candidate synthesis|study)\s*[:—–-]\s*','',title,flags=re.I)
        if j:
            titles.append(title)
        pages.append((f'{slug}-{j:02d}',label,title if j else 'Итог · '+label,f))
    groups[slug]=titles
assert len({p[0] for p in pages})==len(pages)
names={}
for key,_,_,path in pages:
    if path.name not in ('report.md','paired.md'):
        names.setdefault(path.name,key)
names.update({str(row[3].relative_to(Q)):row[0] for row in pages if Q in row[3].parents})
by_dir={(f.parent, f.name):key for key,_,_,f in pages}
page_dirs={key:f.parent for key,_,_,f in pages}
ids={row[0] for row in pages}
links={}
def href(raw, source_key):
    if raw.startswith(('https://','http://')) and urlsplit(raw).hostname:
        return raw
    raw = unquote(raw)
    name=Path(urldefrag(raw).url).name
    if raw == 'report.md' and source_key in ('brpairs','ukpairs'):
        return '#brazil' if source_key=='brpairs' else '#government'
    if raw == 'paired.md' and source_key in ('brazil','government'):
        return '#brpairs' if source_key=='brazil' else '#ukpairs'
    if name=='Исследование PolicyOS.html':
        key=urldefrag(raw).fragment
        return '#'+key if key in ids else '#start'
    tail='/'.join(Path(urldefrag(raw).url).parts[-2:])
    if '/' in tail and tail in names:
        return '#'+names[tail]
    if urldefrag(raw).url==name and (page_dirs[source_key], name) in by_dir:
        return '#'+by_dir[page_dirs[source_key],name]
    if name in names:
        return '#'+names[name]
    if raw.startswith('#') and raw[1:] in ids:
        return raw
    return None
class Clean(HTMLParser):
    allowed = set("h1 h2 h3 h4 h5 h6 p em strong blockquote code pre ul li ol hr br a table thead tbody tr td th del sup sub".split())
    def __init__(self, key):
        super().__init__()
        self.key=key
        links[key]=set()
        self.content=[]
    def handle_starttag(self, tag, attrs):
        if tag not in self.allowed:
            return
        attr=''
        if tag=='a':
            dest=href(dict(attrs).get('href') or '', self.key)
            if dest:
                attr=' href="'+escape(dest,quote=True)+'"'
                if not dest.startswith('#'):
                    links[self.key].add(urldefrag(dest).url)
                    attr+=' target="_blank" rel="noreferrer noopener"'
        if tag=='a':
            self.open_anchor=bool(attr)
            if not attr:
                return
        self.content.append(f'<{tag}{attr}>')
    def handle_endtag(self, tag):
        if tag=='a' and not getattr(self,'open_anchor',False):
            return
        if tag in self.allowed and tag not in ('hr','br'):
            self.content.append(f'</{tag}>')
    def handle_data(self,data):
        self.content.append(escape(data))
rows=[]
articles=[]
for key, group, title, source in pages:
    assert source.resolve()==source
    body=source.read_text()
    if key=='roadmap':
        body=body.split('<!-- research-start -->',1)[1].split('<!-- research-end -->')[0]
    parsed=Clean(key)
    parsed.feed(markdown.markdown(body,extensions=['tables','fenced_code','sane_lists']))
    parsed.close()
    label=escape(group)
    caption=escape(title)
    lc=len(links[key])
    rows.append(f'<a data-group="{label}" data-key="{key}" href="#{key}"><b>{caption}</b><span>{label}</span></a>')
    inner=''.join(parsed.content)
    if key == 'laboratory':
        inner += '<div class="lab">\n<div class="trial">\n<small>01 / Поиск</small>\n<h2>Какой вариант не попал в расчёт?</h2>\n<p>В программе А можно отозвать обещание. В Б деньги гарантированы. Для В меняется получатель. Оценки до проверки равны 0,9, 0,8 и 0,1. Каждая проверка стоит одну единицу.</p>\n<div class="adjust"><label for="l-slots">Мест в очереди</label><select id="l-slots"><option>1</option><option selected>2</option><option>3</option></select></div>\n<div class="adjust"><label for="l-order">Выбирать сначала</label><select id="l-order"><option value="roles">Разные виды действий</option><option value="score">Наибольшую оценку</option></select></div>\n<div class="live" aria-live="polite" aria-atomic="true">\n<div class="pair"><div>Делить по действию<strong id="l-current"></strong></div><div>Учесть право отзыва<strong id="l-split"></strong></div></div>\n<p id="l-cost"></p></div>\n<p class="source">Повтор 72 расписаний на трёх программах. Сравнивается порядок проверки. Выигрыш от самой меры здесь не измерен. <a href="#commitment-00">Условия опыта</a></p>\n</div>\n<div class="trial">\n<small>02 / Бюджет</small>\n<h2>Сколько денег действительно доступно?</h2>\n<p>Объявлено 100. К пятнице пришло 70. Под прежние обязательства нужно 10, ещё 20 разрешено использовать только на другую цель. Верхний предел расходов на новую программу равен 60.</p>\n<div class="adjust"><label for="l-day">Смена назначения 20</label><select id="l-day"><option value="none">Пока не подтверждена</option><option value="today">К пятнице</option><option value="late">В понедельник</option></select></div>\n<div class="adjust"><label for="l-stage">Стоимость этапа</label><select id="l-stage"><option>35</option><option selected>50</option><option>60</option><option>65</option></select></div>\n<div class="live" aria-live="polite" aria-atomic="true"><div class="pair"><div>Доступно в пятницу<strong id="l-net"></strong></div><div>Не хватает<strong id="l-gap"></strong></div></div>\n<div class="ruler" aria-hidden="true"><span id="l-bar"></span><b id="l-mark"></b></div>\n<p id="l-outcome"></p></div>\n<p class="source">Закрашена доступная сумма, черта показывает цену этапа. Достаточность средств сама по себе не доказывает готовность услуги. <a href="#redistribution-00">Основания расчёта</a></p>\n</div>\n<div class="trial">\n<small>03 / Критерий успеха</small>\n<h2>Почему при одинаковом среднем доходе выбор меняется?</h2>\n<p>У четырёх детей доходы 42, 58, 65 и 95 в обеих программах. У остальных пяти человек в А доходы 60, 70, 80, 90, 160, в Б они равны 80, 90, 90, 100, 100. Среднее в обеих программах равно 80. Цена А равна 4, цена Б равна 2.</p>\n<p>Ищем самый дешёвый вариант, где строго ниже 60% медианы живёт не более 1/8 детей. При четырёх детях это значит, что за чертой не должно остаться ни одного.</p>\n<div class="adjust"><label for="l-base">Медиана для Б</label><select id="l-base"><option value="fresh">Пересчитать</option><option value="old">Взять из А</option><option value="range">Известны лишь границы 70–90</option></select></div>\n<div class="live" aria-live="polite" aria-atomic="true"><div class="pair"><div>За чертой в А<strong id="l-a"></strong></div><div>За чертой в Б<strong id="l-b"></strong></div></div>\n<p id="l-best"></p></div>\n<p class="source">Вариант со старой медианой даёт результат при дополнительном допущении. Для фиксированной черты 48 в обеих программах за ней оказывается один ребёнок. <a href="#inverse-00">Как проверить критерий</a></p></div>\n<div class="trial">\n<small>04 / Причина и выбор группы</small>\n<h2>Кому поможет переход на программу 1?</h2>\n<p>В городе 24 равновероятных случая. По восемь человек сами выбрали программы 0, 1 и 2. Успеха достигли соответственно 2, 6 и 4 человека. Для тех же жителей известна точная доля успеха при назначении всем программы 1. Это 14 из 24. Считаем, что результат человека при том же назначении сохраняется.</p>\n<div class="adjust"><label for="l-cohort">Для кого считаем успех при назначении программы 1</label><select id="l-cohort"><option value="0">Выбрали программу 0</option><option value="1">Выбрали программу 1</option><option value="2">Выбрали программу 2</option><option value="other">Все, кто выбрал 0 или 2</option><option value="all">Все жители</option></select></div>\n<div aria-live="polite" aria-atomic="true" class="live">\n<div class="pair"><div>Модель А<strong id="l-modela"></strong></div><div>Модель Б<strong id="l-modelb"></strong></div></div>\n<p id="l-inference"></p></div>\n<p>В обеих моделях при назначении программы 0 число успехов в исходных группах равно 2, 2, 4, а для программы 2 — 6, 6, 4. Для программы 1 первая модель даёт 1, 6, 7, вторая — 7, 6, 1. Совпадают все наблюдаемые итоги и результаты назначения каждой программы в целом.</p>\n<p class="source">Это придуманный пример с точными долями. Для оценки перехода конкретной группы нужен результат назначения в этой группе или другое проверенное основание для переноса. <a href="https://proceedings.mlr.press/r7/shpitser09a.html" rel="noopener noreferrer" target="_blank">Почему важен исходный выбор</a></p>\n</div>\n<div class="trial">\n<small>05 / Цена информации</small>\n<h2>Когда стоит начать с бесполезного вопроса?</h2>\n<p>Оставить прежнюю меру стоит 5. Новая мера стоит 2, если одновременно есть помещение, деньги и команда. Иначе она стоит 8. Пусть каждое условие выполняется с вероятностью ½ независимо от остальных. Все ответы точны. При равенстве сохраняем прежнюю меру.</p>\n<p>Даже два ответа «да» оставляют среднюю цену новой меры равной 5. Третий ответ может снизить её до 2. До начала работы шанс трёх «да» равен ⅛. Выигрыш от полного знания до расходов — 0,375.</p>\n<div class="adjust"><label for="l-price">Цена одного ответа</label><select id="l-price"><option value="20">0,02</option><option value="150">0,15</option><option value="200" selected>0,20</option><option value="250">0,25</option></select></div>\n<div class="adjust"><label for="l-rounds">Сколько раундов до решения</label><select id="l-rounds"><option value="1">1</option><option value="2">2</option><option value="3" selected>3</option></select></div>\n<div class="adjust"><label for="l-reserve">Максимум ответов в любом случае</label><select id="l-reserve"><option value="2">2</option><option value="3" selected>3</option></select></div>\n<div class="live" aria-live="polite" aria-atomic="true">\n<div class="pair"><div>Выгода от покупки сразу<strong id="l-all"></strong></div><div>Лучший результат с правом отказаться<strong id="l-opt"></strong></div></div>\n<p id="l-ask"></p></div>\n<p class="source">Суммы даны в единицах потерь. Экономия зависит от возможности остановиться после первого «нет». <a href="#taskmarket-00">Как выбрать следующее поручение</a></p>\n</div>\n<button type="button" id="l-reset">Вернуть исходные условия</button>\n<a href="#ahead">Задачи и проверки</a>\n</div>'
    cyrillic = sum('а' <= x.lower() <= 'я' for x in body)
    lang = 'ru' if cyrillic>len(body)*0.1 else 'en'
    articles.append(f'<article id="{key}" lang="{lang}" hidden><small>{label} · {key} · внешних адресов {lc}</small>{inner}</article>')
total=len(set().union(*links.values()))
options=''.join(f'<option>{escape(g)}</option>' for g in dict.fromkeys(x[1] for x in pages))
page="""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>PolicyOS · Исследование решений</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f9f8f3;color:#162f32;font:16px/1.62 system-ui,sans-serif}
main{display:grid;grid-template-columns:minmax(275px,335px) 1fr;max-width:1500px;margin:auto}
aside{display:flex;flex-direction:column;height:100vh;position:sticky;top:0;padding:22px 15px 0;border-inline-end:1px solid #d2dbd5;background:#edf2ef}
h1,h2,h3{line-height:1.19;letter-spacing:-.02em;text-wrap:balance}
h1{font:540 clamp(27px,3.3vw,45px)/1.13 Georgia,serif;margin:12px 0 24px}h2{margin-top:2em;font-size:24px}
a{color:#02655e;text-underline-offset:3px}nav{overflow:auto;flex:1;min-height:100px;padding-block-end:20px}
nav a{display:block;color:inherit;font-size:14px;line-height:1.4;padding:10px 12px;text-decoration:none;border-bottom:1px solid #d5dbda}
nav span{display:block;font-size:12px;opacity:.85;margin-top:4px}nav a:hover{background:#dbe7e1}nav a[aria-current]{color:white;background:#10554f;border-radius:7px}
[hidden]{display:none!important}input,select,button{font:inherit;font-size:14px;max-width:100%;border:1px solid #a9b9b2;border-radius:6px;padding:9px;color:inherit;background:#fff}
select,input{margin-top:9px}button{cursor:pointer}small,.sub{font-size:13px;color:#45655d}
.brand{display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:18px;font-weight:690}
section{padding:4vh clamp(20px,5vw,78px) 70px;min-width:0;overflow-wrap:anywhere}
article{max-width:860px;margin:auto;font-size:17px}header{max-width:860px;margin:0 auto 30px;border-bottom:1px solid #d5dbda;padding-bottom:14px;display:flex;gap:18px;flex-wrap:wrap;font-size:14px}
li{margin-bottom:9px}strong{color:#133c37}code{font-size:.86em}pre{overflow:auto;padding:15px;background:#ebefec;border-radius:6px}
table{border-collapse:collapse;display:block;overflow:auto;font-size:14px;line-height:1.5}
td,th{border-bottom:1px solid #cbd6cf;text-align:left;padding:10px;min-width:140px;vertical-align:top}th{background:#e8efea}
#meter{padding:10px 4px}#toggle{display:none}
@media(max-width:770px){main{display:block}aside{height:auto;position:static;padding:12px 16px}#toggle{display:block}nav{max-height:38vh}aside:not(.open) :is(input,select,nav,#meter){display:none}section{padding-top:16px}article{font-size:16px}header{gap:12px;margin-bottom:16px}}
@media print{aside,header{display:none}section{padding:0}main{display:block}table{display:table}pre{white-space:pre-wrap}}
.trial{border-top:2px solid #315853;padding:20px 0 24px;break-inside:avoid}.trial small{font-weight:700;letter-spacing:.05em;text-transform:uppercase}.trial h2{margin:.5em 0 .65em}.trial .adjust,.trial .pair{display:grid;grid-template-columns:1fr 1fr;gap:12px;align-items:center}.trial .adjust{font-size:16px;margin:12px 0}.trial select{margin:0;width:100%;font-size:16px;min-width:0}.live{background:#e4efeb;border-radius:10px;padding:18px;margin-top:20px}.pair{font-size:14px}.trial strong{font:540 clamp(25px,3.7vw,38px)/1.35 Georgia,serif;font-variant-numeric:tabular-nums;display:block}.trial .source{font-size:15px;color:#34544e}.live p{margin:12px 0 0}.ruler{height:12px;background:#fdfdfb;position:relative;margin:16px 0}.ruler span{display:block;background:#17635b;height:100%}.ruler b{width:3px;position:absolute;top:-5px;bottom:-5px;background:#7d3612}.lab button{margin-right:1.2em}.lab :focus-visible{outline:3px solid #b05221;outline-offset:3px}@media(max-width:570px){.trial .adjust{grid-template-columns:1fr;gap:4px}.trial .pair{align-items:start}.live{padding:13px}}@media print{.live,.ruler,.ruler span,.ruler b{print-color-adjust:exact}.lab button{display:none}}
</style></head><body>
<main><aside><div class=brand>PolicyOS / Исследования <button id=toggle aria-expanded=false>Поиск</button></div>
<div class=sub>Направлений __groups__ · разборов __cases__ · рецензий __reviews__</div>
<input id=query aria-label="Поиск по тексту" type=search placeholder="Поиск по тексту или адресу">
<select id=group aria-label="Раздел"><option value="">Все разделы</option>__options__</select>
<small id=meter aria-live=polite></small><nav>__rows__</nav></aside>
<section><header><a href="#start">Выводы</a><a href="#laboratory">Проверить на числах</a><a href="#experience">Интерфейс</a><a href="#followup">Новые решения</a><a href="#cycles">Синтез</a><a href="#roadmap">План работ</a><a href="#observations">Опыты</a><span class=sub>__total__ разных веб-адресов</span></header>
<noscript>Для поиска и чтения включите JavaScript или откройте исходные файлы Markdown.</noscript>__articles__</section></main><script>
const $=s=>document.querySelector(s), pane=$('aside'), q=$('#query'), group=$('#group'), toggle=$('#toggle');
const entries=Array.from(document.querySelectorAll('nav a')).map(a=>{
const page=document.getElementById(a.dataset.key);
return {a,page,text:[a.textContent,a.dataset.key,page.textContent,...Array.from(page.querySelectorAll('a[href]'),x=>x.getAttribute('href'))].join(' ').toLowerCase()}});
function filter(){
const words=q.value.trim().toLowerCase().split(/ +/);let n=0;
for(const row of entries){row.a.hidden=!!(group.value&&group.value!==row.a.dataset.group)||!words.every(w=>row.text.includes(w));if(!row.a.hidden)n++}
$('#meter').textContent=n?'Найдено '+n+' из '+entries.length:'Нет совпадений. Измените запрос.';
}
function toggleNav(open){pane.classList.toggle('open',open);toggle.setAttribute('aria-expanded',String(open));toggle.textContent=open?'Закрыть':'Поиск'}
function show(){
const key=location.hash.slice(1);
const current=entries.find(x=>x.a.dataset.key===key)||entries[0];
for(const row of entries){row.page.hidden=row!==current; row.a.removeAttribute('aria-current')}
current.a.setAttribute('aria-current','page');
toggleNav(false);
document.title=current.a.querySelector('b').textContent+' · PolicyOS';
if(!current.a.hidden)current.a.scrollIntoView({block:'nearest'});
window.scrollTo(0,0);
}
toggle.onclick=()=>toggleNav(!pane.classList.contains('open'));
q.oninput=group.onchange=filter;
q.onkeydown=e=>{if(e.key==='Enter'){let item=entries.find(r=>!r.a.hidden&&r.a.dataset.key===q.value.trim().toLowerCase())||entries.find(r=>!r.a.hidden);if(item)item.a.click()}};
(()=>{
const el=id=>document.getElementById("l-"+id),say=(id,msg)=>el(id).textContent=msg;
function calculate(){
 const price=Number(el("price").value), rounds=Number(el("rounds").value), allowed=el("reserve").value==="3";
 const mean=[0,3,2,1.75][rounds], gain=375-price*mean;
 const money=v=>(v/1000).toLocaleString("ru-RU",{maximumFractionDigits:4});
 say("all",allowed?money(375-3*price):"Не хватает лимита");
 say("opt",money(allowed?Math.max(0,gain):0));
 const route=["","Спросить всех сразу.","Сначала задать один вопрос. При «да» задать два остальных вместе.","Спрашивать по очереди до первого «нет» или третьего «да»."][rounds];
 say("ask",!allowed?"Оставить прежнюю меру. Двух ответов недостаточно. Лимит нужен и на случай третьего запроса.":(gain>0?route:"Оставить прежнюю меру. Даже лучшая полная проверка не окупится.")+" В среднем полная проверка потребует "+money(mean*1000)+" ответа и обойдётся в "+money(price*mean)+".");

 const n=Number(el("slots").value),cover=el("order").value==="roles";
 const first=(cover?["А","В","Б"]:["А","Б","В"]).slice(0,n),second=["А","Б","В"].slice(0,n);
 say("current",first.join(" → "));say("split",second.join(" → "));
 say("cost",n===1?"Проверяется только А. Дешёвая предварительная оценка пока определяет весь выбор.":n===3?(cover?"Проверены все варианты. Изменился лишь порядок.":"Все три места заполнены в порядке предварительной оценки."):cover?"С учётом права отзыва в очередь входит Б. На нового получателя В места уже нет.":"Оба раза проверяются А и Б. Семейства не влияют на очередь по оценке.");
 const day=el("day").value, net=Math.min(60,70-10-(day==="today"?0:20)),stage=Number(el("stage").value),gap=Math.max(0,stage-net);
 say("net",net);say("gap",gap);el("bar").style.width=net+"%";el("mark").style.left=stage+"%";
 say("outcome",(gap?"Этап к пятнице не финансируется полностью.":"Этап проходит по деньгам. Остаток равен "+(net-stage)+".")+(day==="late"?" Подтверждение в понедельник изменит следующий период.":"")+(stage>60?" Даже своевременного разрешения недостаточно из-за предела 60.":""));
 const cohort=el("cohort").value, group=cohort==="all"?[0,1,2]:cohort==="other"?[0,2]:[Number(cohort)];
 const report=v=>group.reduce((s,i)=>s+v[i],0)+" из "+8*group.length;
 const ma=report([1,6,7]),mb=report([7,6,1]);
 say("modela",ma);say("modelb",mb);
 say("inference",ma!==mb?"Для этой группы единственного ответа нет. Из 14 успехов 6 уже приходятся на выбравших программу 1. Остальные 8 можно распределить между двумя группами по-разному. Даже 0 и 8 успехов в выбранной группе согласуются с данными.":cohort==="other"?"Ответ известен. Из 14 вычитаем 6 прежних успехов на программе 1. Остаётся 8 из 16. Уточнить число для каждой группы в отдельности пока нельзя.":cohort==="1"?"Это прежнее назначение. По условию результат сохраняется, поэтому достаточно наблюдения.":"Это результат назначения программы всему городу. Он дан в условии.");
 const children=[42,58,65,95],med=rest=>children.concat(rest).sort((a,b)=>a-b)[4],below=m=>children.filter(x=>5*x<3*m).length;
 const mode=el("base").value, a=med([60,70,80,90,160]), b=med([80,90,90,100,100]), vals=mode==="fresh"?[b]:mode==="old"?[a]:[a,b];
 const rates=vals.map(below);
 say("a",below(a)+" из 4");say("b",rates.join("–")+" из 4");
 say("best",mode==="range"?"А выполнима. При пороге от 42 до 54 ответ для Б неизвестен. Минимальная цена пока между 2 и 4.":mode==="fresh"?"Пороги равны 42 и 54. При строгом сравнении доход 42 проходит в А. Выбор — А за 4.":"Один порог 42 для обеих программ ошибочно делает Б за 2 победителем, если правило требует собственного пересчёта.");
}
document.querySelectorAll(".lab select").forEach(s=>s.addEventListener("change",calculate));
el("reset").onclick=()=>{document.querySelectorAll(".lab select").forEach(s=>s.selectedIndex=[...s.options].findIndex(o=>o.defaultSelected) >=0?[...s.options].findIndex(o=>o.defaultSelected):0);calculate()};
calculate();
})();
window.onhashchange=show;filter();show();
document.addEventListener('click',e=>{const a=e.target.closest('a[href^="#"]');if(a && a.hash===location.hash){e.preventDefault();show()}});
</script></body></html>"""
for key,s in (('groups',str(len(groups))),('cases',str(sum(len(v)-1 for v in groups.values()))),('reviews',str(len(reviews))),('options', options),('total',str(total)),('rows',''.join(rows)),('articles',''.join(articles))):
    page=page.replace('__'+key+'__',s)
guard()
assert not OUT.is_symlink() and (not OUT.exists() or OUT.stat().st_nlink==1)
with tempfile.NamedTemporaryFile(dir=R, mode='w',encoding='utf-8',delete=False) as tmp:
    tmp.write(page)
os.replace(tmp.name,OUT)
print(OUT.name, len(pages), total, OUT.stat().st_size)
