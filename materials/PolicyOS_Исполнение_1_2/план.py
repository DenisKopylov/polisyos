"""Локальный журнал работ PolicyOS. Python 3.11+, только стандартная библиотека."""
import argparse
import csv
import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import unicodedata
from pathlib import Path

root = Path(__file__).resolve().parent
EXPECTED_BLOCK_IDS = (
    [f'{i:02}' for i in range(1, 11)]
    + ['Стенд-1']
    + ['11', 'Модели']
    + [f'{i:02}' for i in range(12, 27)]
    + ['Сценарии']
    + ['Стенд-2']
    + [f'{i:02}' for i in range(27, 31)]
    + ['Стенд-3', '31', '32']
)
MIN_FREE_BYTES = 3 * 1024**3
MAX_PROOF_BYTES = 16 * 1024 * 1024
MAX_TEARDOWN_BYTES = 1024 * 1024


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canon(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':'), sort_keys=True)


def normal(s):
    return unicodedata.normalize('NFC', str(s))


def require(cond, msg):
    if not cond:
        raise ValueError(msg)


def filehash(p):
    with p.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def verify():
    files = set()
    for line in (root / 'SHA256SUMS.txt').read_text().splitlines():
        sha, name = line.split('  ', 1)
        p = root / name
        require(
            name not in files
            and root in p.resolve().parents
            and p.is_file()
            and not p.is_symlink()
            and filehash(p) == sha,
            'Расхождение в файле ' + name,
        )
        files.add(name)
    require(
        {'План.json', 'план.py', 'Начать.html'} <= files,
        'Неполный манифест',
    )
    print('Проверены файлы комплекта:', len(files))


def schema():
    spec = json.loads((root / 'План.json').read_text())
    blocks = spec['blocks']
    require([b['id'] for b in blocks] == EXPECTED_BLOCK_IDS, 'Неверный состав или порядок 37 блоков')
    tasks = {}
    block_by_id = {b['id']: b for b in blocks}
    block_for_task = {}
    block_position = {b['id']: i for i, b in enumerate(blocks)}

    for i, b in enumerate(blocks):
        bid = b['id']
        expected_predecessor = blocks[i - 1]['tasks'][-1]['id'] if i else None
        require(
            b['predecessor'] == expected_predecessor,
            'Не определён вход блока ' + bid,
        )
        if i + 1 < len(blocks):
            next_id = blocks[i + 1]['id']
            require(
                next_id in b['handoff']['consumers'],
                'Нет передачи в следующий блок ' + bid,
            )

        seen = set()
        dependent = set()
        for t in b['tasks']:
            n = t['id']
            require(
                re.fullmatch(re.escape(bid) + r'\.\d{2}', n) is not None
                and n not in tasks
                and set(t['needs']) <= seen,
                n + ' — неверный ID или топологический порядок зависимостей',
            )
            require(
                len(t['needs']) == len(set(t['needs']))
                and t['mode'] in ('local', 'cloud', 'client'),
                n + ' — профиль или повторы',
            )
            if bid.startswith('Стенд-'):
                require(t['mode'] == 'cloud', n + ' — на стендовом блоке нужен профиль cloud')
            elif bid == '32':
                require(t['mode'] in ('local', 'client'), n + ' — в блоке 32 допустимы local или client')
            else:
                require(t['mode'] == 'local', n + ' — вне стенда допустим только профиль local')
            for k in ('title', 'where', 'work', 'accept', 'break', 'proof', 'room'):
                require(len(t[k].strip()) > 3, n + ' — нет ' + k)
            seen.add(n)
            dependent.update(t['needs'])
            tasks[n] = t
            block_for_task[n] = bid
        require(seen and seen - dependent == {b['tasks'][-1]['id']}, 'Оборвана ветка ' + bid)

    require(
        len(spec['cases']) == 64 and len(spec['topics']) == 120 and len(spec['gaps']) == 25,
        'Изменён перечень обязательств',
    )
    for group, key in [('cases', 'case'), ('topics', 'topic')]:
        for row in spec[group]:
            target = tasks[row['task']]
            require(
                any(tag[0] == key + '-' + row.get('num', row.get('code')) for tag in target['bind']),
                'Потеряна связь с задачей ' + row['task'],
            )
    for row in spec['gaps']:
        for bid in row['blocks']:
            require(bid in block_by_id, 'Неизвестный блок в gap ' + row['num'] + ': ' + bid)
            require(
                any(tag[0] == 'gap-' + row['num'] for tag in block_by_id[bid]['tasks'][-1]['bind']),
                'Пропущено испытание в блоке ' + bid,
            )
    return spec, blocks, tasks, block_by_id, block_for_task, block_position


spec, blocks, tasks, block_by_id, block_for_task, block_position = schema()
base = digest(canon(spec).encode())
labels = {
    'ready': 'готова',
    'wait': 'ожидает входа',
    'active': 'в работе',
    'hold': 'препятствие',
    'done': 'принята',
    'reopened': 'нужен повтор или короткая сверка',
    'deferred': 'локальная часть готова',
}


def require_space(folder):
    probe = folder
    while not probe.exists():
        parent = probe.parent
        require(parent != probe, 'Не удалось определить том журнала')
        probe = parent
    require(probe.is_dir(), 'Путь к журналу не является каталогом')
    free = shutil.disk_usage(probe).free
    require(free >= MIN_FREE_BYTES, 'Для записи журнала нужно не менее 3 ГиБ свободного места')


def open_db(folder, writable):
    folder = folder.resolve()
    require(
        not (folder == root or root in folder.parents and folder.parts[len(root.parts)] != 'Ход'),
        'Внутри комплекта разрешена только папка Ход',
    )
    db_path = folder / 'работа.sqlite'
    if not writable and not db_path.exists():
        con = sqlite3.connect(':memory:', timeout=10, isolation_level=None)
        con.execute(
            'CREATE TABLE history(seq INTEGER PRIMARY KEY,task TEXT,state TEXT,payload TEXT,prev TEXT,checksum TEXT)'
        )
        return con
    if writable:
        folder.mkdir(exist_ok=True, parents=True)
        con = sqlite3.connect(db_path, timeout=10, isolation_level=None)
        con.execute('PRAGMA foreign_keys=ON')
        con.execute('BEGIN IMMEDIATE')
        con.execute(
            'CREATE TABLE IF NOT EXISTS history(seq INTEGER PRIMARY KEY,task TEXT,state TEXT,payload TEXT,prev TEXT,checksum TEXT)'
        )
        return con
    require(db_path.is_file() and not db_path.is_symlink(), 'Файл журнала не является обычным файлом')
    con = sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=10, isolation_level=None)
    con.execute('PRAGMA foreign_keys=ON')
    return con


def read(con):
    tail = base
    events = []
    recent = {}
    for seq, n, state, payload, prev, checksum in con.execute('SELECT * FROM history ORDER BY seq'):
        require(
            seq == len(events) + 1
            and prev == tail
            and digest(canon([seq, n, state, payload, prev]).encode()) == checksum
            and n in tasks,
            'Цепочка журнала расходится с планом или предыдущей записью',
        )
        event = {'no': seq, 'id': n, 'state': state, **json.loads(payload), 'hash': checksum}
        events.append(event)
        recent[n] = event
        tail = checksum
    return events, recent


def write(con, events, recent, n, state, record):
    old = events[-1]['hash'] if events else base
    seq = len(events) + 1
    payload = canon(record)
    h = digest(canon([seq, n, state, payload, old]).encode())
    con.execute('INSERT INTO history VALUES(?,?,?,?,?,?)', (seq, n, state, payload, old, h))
    event = dict(no=seq, id=n, state=state, hash=h, **record)
    events.append(event)
    recent[n] = event


def block_for(n):
    return block_by_id[block_for_task[n]]


def is_block_exit(n):
    return n == block_for(n)['tasks'][-1]['id']


def is_cloud_block_exit(n):
    b = block_for(n)
    return is_block_exit(n) and any(t['mode'] == 'cloud' for t in b['tasks'])


def affected_by_reopen(n):
    bid = block_for_task[n]
    b = block_by_id[bid]
    affected = {n}
    changed = True
    while changed:
        changed = False
        for task in b['tasks']:
            ident = task['id']
            if ident not in affected and affected.intersection(task['needs']):
                affected.add(ident)
                changed = True
    if b['tasks'][-1]['id'] in affected:
        start = block_position[bid] + 1
        for later in blocks[start:]:
            affected.update(task['id'] for task in later['tasks'])
    return affected


def stale_tasks(events):
    latest_done = {}
    for event in events:
        if event['state'] == 'done':
            latest_done[event['id']] = event
    stale = set()
    for event in events:
        if event['state'] != 'reopened' or event.get('action') != 'reopen':
            continue
        impacted = affected_by_reopen(event['id'])
        for ident in impacted:
            completed = latest_done.get(ident)
            if completed and completed['no'] < event['no']:
                stale.add(ident)
    return stale


def states(events, recent):
    stale = stale_tasks(events)
    result = {}
    gate = True
    for b in blocks:
        for t in b['tasks']:
            n = t['id']
            prev = recent.get(n, {}).get('state')
            ready = gate and all(result[k] == 'done' for k in t['needs'])
            if prev == 'done' and n in stale:
                state = 'reopened' if ready else 'wait'
            else:
                state = prev if prev else ('ready' if ready else 'wait')
            if state in ('reopened', 'hold', 'active', 'deferred') and not ready:
                state = 'wait'
            require(not (prev == 'done' and not ready and n not in stale), 'Не подтверждён предшественник ' + n)
            result[n] = state
        gate = gate and all(result[t['id']] == 'done' for t in b['tasks'])
    return result


def summary(status, only=None):
    for b in blocks:
        if only and only != b['id']:
            continue
        nums = [t['id'] for t in b['tasks']]
        count = sum(status[x] == 'done' for x in nums)
        print(b['id'], f'{count:2}/{len(nums):2}', b['title'])
        for n in nums:
            if status[n] not in ('wait', 'done') or only:
                print(' ', n, labels[status[n]], '·', tasks[n]['title'])
    print('Всего принято', sum(v == 'done' for v in status.values()), 'из', len(tasks), '. Учитывается число задач, без оценки человеко-часов.')


def save(folder, events, recent, status):
    src = (root / 'Начать.html').read_text()
    data = json.dumps(
        {
            'status': status,
            'last': {
                k: {field: v[field] for field in ('actor', 'when', 'note')}
                for k, v in recent.items()
            },
        },
        ensure_ascii=False,
    ).replace('<', '\\u003c')
    dest = folder / 'Состояние.html'
    text = src.replace('const progress=null;', 'const progress=' + data + ';').replace('href="', 'href="')
    import urllib.parse

    prefix = urllib.parse.quote(os.path.relpath(root, folder).replace(os.sep, '/'), safe='/') + '/'
    text = text.replace('const prefix="";', 'const prefix=' + json.dumps(prefix) + ';')
    require('const progress=null;' not in text and data in text, 'Не найден шаблон состояния')
    tmp = dest.with_suffix('.tmp')
    tmp.write_text(text)
    tmp.replace(dest)
    with (folder / 'События.jsonl').open('w') as f:
        for event in events:
            f.write(canon(event) + '\n')
    print(dest)


def receipt_path(value, folder, limit, label):
    p = Path(value).expanduser()
    require(
        p.is_file() and not p.is_symlink() and 0 < p.stat().st_size <= limit,
        f'Нужен обычный файл {label} размером от 1 байта до {limit} байт',
    )
    return os.path.relpath(p.resolve(), folder), filehash(p)


def receipt_valid(folder, event, path_key, hash_key, limit):
    name = event.get(path_key)
    expected = event.get(hash_key)
    if not name or not expected:
        return False
    p = folder / name
    try:
        return (
            p.is_file()
            and not p.is_symlink()
            and 0 < p.stat().st_size <= limit
            and filehash(p) == expected
        )
    except OSError:
        return False


def proof_chain_valid(folder, event, by_no):
    current = event
    visited = set()
    while True:
        if current['no'] in visited or not receipt_valid(
            folder, current, 'proof', 'proof_sha256', MAX_PROOF_BYTES
        ):
            return False
        visited.add(current['no'])
        source_no = current.get('reuse_of')
        if source_no is None:
            return True
        source = by_no.get(source_no)
        if (
            source is None
            or source['state'] != 'done'
            or source.get('hash') != current.get('reuse_source_hash')
        ):
            return False
        current = source


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        'action',
        choices=[
            'check', 'status', 'ready', 'show', 'start', 'hold', 'resume',
            'accept', 'reopen', 'revalidate', 'export', 'history',
            'supplement', 'verify-receipts',
        ],
    )
    parser.add_argument('task', nargs='?')
    parser.add_argument('--dir', type=Path, default=root / 'Ход')
    for arg in (
        'actor', 'note', 'proof', 'revision', 'negative', 'reviewer', 'change',
        'profile', 'decision', 'boundary', 'invariant', 'teardown',
    ):
        parser.add_argument('--' + arg, default='')
    args = parser.parse_args()
    action = args.action
    n = args.task

    if action == 'check':
        verify()
        print('Проверены зависимости и состав', len(tasks), 'задач')
        return
    if action == 'show':
        require(n in tasks, 'Укажите существующую задачу')
        t = tasks[n]
        b = block_for(n)
        view = {
            **t,
            'block_entry': b['entry'],
            'block_predecessor': b['predecessor'],
            'materials': b['refs'],
            'details': 'Блоки/' + b['id'] + '.md',
        }
        if is_block_exit(n):
            view.update(exit=b['exit'], handoff=b['handoff'], replan=b['replan'])
        print(json.dumps(view, ensure_ascii=False, indent=2))
        return
    if action == 'status' and n:
        require(n in block_by_id, 'Укажите ID блока из плана, например 03 или Стенд-1')

    folder = args.dir.resolve()
    read_only = action in ('status', 'ready', 'history', 'verify-receipts')
    if not read_only:
        require_space(folder)
    con = open_db(folder, writable=not read_only)
    try:
        events, recent = read(con)
        status = states(events, recent)
        if action == 'verify-receipts':
            if n:
                require(n in tasks and status[n] == 'done', 'Нет действующей приёмки этой задачи')
            invalid = []
            count = 0
            by_no = {event['no']: event for event in events}
            for ident, event in recent.items():
                if status[ident] != 'done' or (n and ident != n):
                    continue
                count += 1
                if not proof_chain_valid(folder, event, by_no):
                    invalid.append(ident + ' (протокол приёмки)')
                if is_cloud_block_exit(ident) and not receipt_valid(
                    folder, event, 'teardown', 'teardown_sha256', MAX_TEARDOWN_BYTES
                ):
                    invalid.append(ident + ' (протокол освобождения стенда)')
            require(
                not invalid,
                'Верните на проверку задачи с отсутствующим или изменённым протоколом: '
                + ', '.join(invalid),
            )
            print('Проверены файлы протоколов действующих приёмок:', count)
            print('Проверка teardown сверяет только наличие, размер и целостность файла; содержимое и хеш сами по себе не подтверждают отсутствие платных ресурсов.')
        elif action == 'status':
            summary(status, n)
        elif action == 'ready':
            for key, state in status.items():
                if state in ('ready', 'reopened'):
                    print(key, tasks[key]['mode'], tasks[key]['title'])
        elif action == 'history':
            if n:
                require(n in tasks, 'Нет задачи')
            for row in events:
                if not n or row['id'] == n:
                    print(canon(row))
        elif action == 'export':
            save(folder, events, recent, status)
        else:
            require(n in tasks, 'Нужна задача из плана')
            state = status[n]
            t = tasks[n]
            allowed = {
                'start': ('ready', 'reopened'),
                'hold': ('ready', 'active', 'reopened'),
                'resume': ('hold',),
                'accept': ('active',),
                'reopen': ('done',),
                'revalidate': ('reopened',),
                'supplement': ('active', 'hold'),
            }
            require(
                state in allowed[action],
                f'{n} сейчас имеет статус «{labels[state]}». Переход {action} недоступен.',
            )
            record = {
                k: str(v).strip()
                for k, v in vars(args).items()
                if k not in ('dir', 'task')
            }
            if action not in ('accept', 'revalidate'):
                record.pop('proof', None)
            if action != 'accept':
                record.pop('teardown', None)
            record['when'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
            require(record['actor'] and record['note'], 'Укажите исполнителя --actor и содержательную запись --note')
            if action in ('hold', 'resume', 'supplement', 'accept', 'reopen', 'revalidate'):
                require(len(record['note']) >= 12, 'Опишите причину или наблюдаемый исход')
            newstate = {
                'start': 'active',
                'hold': 'hold',
                'resume': 'active',
                'accept': 'done',
                'reopen': 'reopened',
                'revalidate': 'done',
                'supplement': state,
            }[action]

            if action == 'accept':
                require(record['profile'] == t['mode'], 'Ожидаемый профиль --profile ' + t['mode'])
                require(
                    record['reviewer'] and record['reviewer'].casefold() != record['actor'].casefold(),
                    'Нужна отдельная проверка --reviewer, допустим независимый агент',
                )
                require(
                    re.fullmatch('[0-9a-f]{40}|[0-9a-f]{64}', record['revision']) is not None,
                    'Укажите полный хеш проверенного снимка --revision',
                )
                require(
                    len(record['negative']) >= 12 and record['negative'] != record['note'],
                    'Укажите наблюдение отрицательного контроля --negative',
                )
                require(
                    len(record['invariant']) >= 12
                    and record['invariant'] not in (record['negative'], record['note']),
                    'Опишите нейтральную замену и сохранённый вывод в --invariant',
                )
                if is_block_exit(n):
                    missing = [f for f in block_for(n)['refs'] if not (root / f).is_file()]
                    require(not missing, 'Восстановите материалы для выхода из блока ' + str(missing))
                require(
                    len(record['change']) >= 8 and len(record['boundary']) >= 8,
                    'Укажите что изменилось --change и границу доказательства --boundary',
                )
                require(record['proof'], 'Укажите --proof с путём к компактному протоколу')
                record['proof'], record['proof_sha256'] = receipt_path(
                    record['proof'], folder, MAX_PROOF_BYTES, 'компактный протокол'
                )
                require(
                    not any(
                        event['id'] != n
                        and event['state'] == 'done'
                        and event.get('proof_sha256') == record['proof_sha256']
                        for event in recent.values()
                    ),
                    'Отдельный протокол нужен для каждой задачи. Общий опыт связывайте ссылкой внутри него.',
                )
                if is_block_exit(n):
                    require(
                        len(record['decision']) >= 18,
                        'Для выхода из блока укажите --decision с выводом и пересмотром следующего блока',
                    )
                if is_cloud_block_exit(n):
                    require(
                        record['teardown'],
                        'Для последней задачи облачного блока укажите --teardown с малым протоколом освобождения стенда',
                    )
                    record['teardown'], record['teardown_sha256'] = receipt_path(
                        record['teardown'], folder, MAX_TEARDOWN_BYTES, 'протокол освобождения стенда'
                    )
                else:
                    record.pop('teardown', None)
            elif action == 'revalidate':
                raw = recent.get(n, {})
                require(
                    raw.get('state') == 'done' and n in stale_tasks(events),
                    'Короткая сверка доступна для прежнего результата, затронутого возвратом другой задачи; иначе используйте start',
                )
                source = next(
                    (event for event in reversed(events) if event['id'] == n and event['state'] == 'done'),
                    None,
                )
                require(source is not None, 'Не найден прежний принятый результат')
                require(
                    record['revision'] and record['revision'] == source.get('revision'),
                    'Для повторного использования укажите ту же --revision, что у прежней приёмки',
                )
                require(record['profile'] == t['mode'], 'Ожидаемый профиль --profile ' + t['mode'])
                require(
                    record['reviewer'] and record['reviewer'].casefold() != record['actor'].casefold(),
                    'Нужна отдельная проверка --reviewer',
                )
                require(
                    len(record['change']) >= 8 and len(record['boundary']) >= 8,
                    'Кратко укажите сверенные входы --change и границу повторного использования --boundary',
                )
                require(record['proof'], 'Укажите --proof с малым протоколом короткой сверки')
                record['proof'], record['proof_sha256'] = receipt_path(
                    record['proof'], folder, MAX_TEARDOWN_BYTES, 'малый протокол короткой сверки'
                )
                require(proof_chain_valid(folder, source, {e['no']:e for e in events}), 'Проверьте старый протокол перед повторным использованием')
                if is_cloud_block_exit(n):
                    require(receipt_valid(folder,source,'teardown','teardown_sha256',MAX_TEARDOWN_BYTES), 'Утеряно доказательство освобождения')
                require(record['proof_sha256'] != source.get('proof_sha256'), 'Нужен свежий протокол перепроверки')
                record['reuse_of'] = source['no']
                record['reuse_source_hash'] = source['hash']
                if source.get('teardown'):
                    record['teardown'] = source['teardown']
                    record['teardown_sha256'] = source['teardown_sha256']
                require(
                    not any(
                        event['id'] != n
                        and event['state'] == 'done'
                        and event.get('proof_sha256') == record['proof_sha256']
                        for event in recent.values()
                    ),
                    'Отдельный протокол сверки нужен для каждой задачи',
                )
            if action == 'supplement':
                require(len(record['decision']) >= 18, 'Опишите дополнение и повторную проверку в --decision')
            write(con, events, recent, n, newstate, record)
            if action == 'reopen':
                # История результатов остаётся нетронутой. Граф зависимостей помечает
                # затронутые приёмки как reopened; revalidate повторно закрывает их по
                # короткому протоколу при совпавшей ревизии входов.
                pass
            status = states(events, recent)
            print(n, labels[status[n]], '· запись', len(events))
        con.commit()
    finally:
        con.close()


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, sqlite3.Error, KeyError, IndexError) as e:
        sys.exit('Проверка не пройдена. ' + str(e))
