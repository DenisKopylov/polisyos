"""Single-writer file budget ledger, no network. Count new snapshot payload bytes only."""
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from statistics import median
from polisyos.scientist.orchestration.engine.budget import BudgetState, BudgetLimit
from polisyos.scientist.orchestration.engine.budget_ledger import FileBudgetLedger
from polisyos.scientist.orchestration.engine.budget_middleware import BudgetMiddleware

with TemporaryDirectory() as scratch:
    path = Path(scratch) / "probe.json"
    ledger = FileBudgetLedger(path, ledger_id="ledger:probe")
    key = "probe"
    middleware = BudgetMiddleware(BudgetState(limits={key:BudgetLimit(key=key, max_usd=Decimal("1"))}), ledger=ledger)
    cumulative = 0
    times = []
    for index in range(1, 129):
        event = "event-%03d" % index
        request = sha256(("in" + event).encode()).hexdigest()
        payload = sha256(("out" + event).encode()).hexdigest()
        args = (key, "simulation", "offline")
        start = perf_counter()
        ledger.begin_producer_event(event, request, *args)
        first = path.stat().st_size
        closed = ledger.settle_producer_event(event, request, payload, *args, Decimal("0.001"), "reported")
        times.append((perf_counter() - start) * 1000)
        second = path.stat().st_size
        cumulative += first + second
        if index in {1, 8, 16, 32, 64, 128}:
            again = FileBudgetLedger(path).resolve_producer_event(event)
            assert again == closed
            print("events", index, "last-pair-bytes", first + second, "cumulative", cumulative,
                  "current-file", second, "median-last<=8-ms", round(median(times[-8:]), 2), flush=True)
