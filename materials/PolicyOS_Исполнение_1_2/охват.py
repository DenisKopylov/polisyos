"""Сверка решений с исходными записями одной таблицы. Python 3.11+."""
from pathlib import Path
from collections import Counter
import argparse, csv, gzip, hashlib, json, re, sys, unicodedata
ROOT = Path(__file__).resolve().parent
def expect(ok, message):
    if not ok:
        raise ValueError(message)
def lines(p):
    op = gzip.open if p.suffix == ".gz" else open
    with op(p, "rt", encoding="utf-8-sig", newline="") as f:
        yield from csv.reader(f, delimiter="\t" if p.suffix == ".tsv" else ",", strict=True)
def records(p):
    it = lines(p)
    header = next(it)
    for index, row in enumerate(it, 1):
        expect(len(row) == len(header), f"Неравная ширина записи {index}")
        yield row
def sha256(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()
def main():
    csv.field_size_limit(16*1024*1024)
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path, help="таблица из поставки, CSV, CSV.GZ или TSV")
    cli.add_argument("decisions", nargs="?", type=Path, help="таблица решений, CSV или CSV.GZ")
    args = cli.parse_args()
    p = args.source.resolve()
    expect(ROOT in p.parents and p.is_file(), "Таблица отсутствует в комплекте")
    rel = unicodedata.normalize("NFC", p.relative_to(ROOT).as_posix())
    manifest = {b:a for a,b in (s.split("  ",1) for s in (ROOT/"SHA256SUMS.txt").read_text().splitlines())}
    expect(rel in manifest and (rel.endswith((".csv",".csv.gz",".tsv"))), "Нужна таблица комплекта")
    digest = sha256(p)
    expect(digest == manifest[rel], "Содержимое исходной таблицы изменено")
    n = sum(1 for _ in records(p))
    print(rel, "записей", n, "sha256", digest)
    if args.decisions is None:
        return
    tasks = {t["id"] for b in json.loads((ROOT/"План.json").read_text())["blocks"] for t in b["tasks"]}
    flags = bytearray(n+1)
    stats = Counter()
    names = ["источник_sha256","с","по","задача","решение","основание","доказательство_sha256"]
    expect(next(lines(args.decisions)) == names, "Ожидается заголовок "+",".join(names))
    for i,row in enumerate(records(args.decisions),1):
        src,left,right,task,decision,basis,proof = row
        start,stop = int(left),int(right)
        at = f"Запись решения {i}. "
        expect(src == digest and task in tasks, at+"Иная версия таблицы или нет задачи")
        expect(1 <= start <= stop <= n, at+"Диапазон за пределами таблицы")
        expect(decision in ("сохранить","изменить","объединить","перенести","удалить","подтверждено","неприменимо","открыто"), at+"Неизвестное решение")
        expect(len(basis.strip())>=12 and re.fullmatch(r"[0-9a-f]{64}", proof) and proof!=digest, at+"Нужно обоснование и хеш протокола")
        expect(flags.find(b"\x01",start,stop+1)<0, at+"Перекрытие с другим решением")
        flags[start:stop+1] = b"\x01"*(stop-start+1)
        stats[decision] += stop-start+1
    print("Распределение",dict(stats))
    missing = flags.count(0)-1
    expect(not missing, f"Без решения {missing}. Первое пропущенное место {flags.find(bytes([0]),1)}")
    expect(not stats["открыто"], "Сохраняются открытые решения")
    print("Все записи учтены один раз. Проверьте содержимое протоколов, применимость группировки и новые записи текущего дерева отдельно.")
if __name__ == "__main__":
    try:
        main()
    except (OSError,ValueError,StopIteration,csv.Error) as err:
        sys.exit("Проверка не пройдена. "+str(err))
