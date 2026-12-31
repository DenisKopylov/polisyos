"""Small independent scheduling experiment. No PolicyOS code, web, or paid calls."""
from __future__ import annotations

import math
import os
import random
import statistics
from pathlib import Path

N = 18
RISK = [1, 2, 3] * (N // 3)
DAYS = 540
REPEATS = 64
ROOT = Path(__file__).resolve().parent


def guard():
    v = os.statvfs(ROOT)
    if v.f_bavail * v.f_frsize < 3 * 1024**3 or (Path.home() / "Downloads/PolicyOS_Работа_1_2/Подготовка-2/.stop-local").exists():
        raise SystemExit("Local disk stop")


def stream(seed, mode):
    rng = random.Random(seed)
    switch = rng.randrange(210, 331)
    hot = set()
    for k in range(3):
        hot.update(rng.sample(list(range(k, N, 3)), 3))
    version = [0] * N
    revision = [0] * N
    days = []
    for day in range(1, DAYS + 1):
        for i in range(N):
            fast = (i in hot) ^ (mode == "switch" and day >= switch)
            p = 0.025 if mode == "flat" else 0.095 if fast else 0.0025
            changed = rng.random() < p
            cosmetic = rng.random() < (0.01 if fast else 0.25)
            version[i] += changed
            revision[i] += changed or cosmetic
        days.append((tuple(version), tuple(revision)))
    return days, switch


def run(seed, mode, scheduler):
    days, switch = stream(seed, mode)
    perm = list(range(N))
    gen = random.Random(seed + 10000)
    for j in range(3):
        group = list(range(j, N, 3))
        shuffled = gen.sample(group, len(group))
        for x, y in zip(group, shuffled):
            perm[x] = y
    # Observers receive only versions from their own paid reads. Values do
    # not reveal how many intervening changes occurred.
    seen, stamp, last = [0]*N, [0]*N, [0]*N
    hits, days_seen = [1.0]*N, [40.0]*N
    # Do two adjacent panels of scheduled reads tend to change together
    # more than their marginal frequencies suggest? Optional reads cannot
    # influence this diagnostic. No threshold is trained on the second panel.
    baseline = [0] * N
    current, previous = set(), None
    adaptive = scheduler != "guarded"
    failures, denom = [0]*3, [0]*3
    jobs = reads = 0
    for day, (world, raw) in enumerate(days, 1):
        due = (day - 1) % N
        ids = [due]
        if day % 2:
            jobs += 1
        else:
            def score(i):
                age = day - last[i]
                source = perm[i] if scheduler == "shuffle" else i
                risk = RISK[i]
                if scheduler == "age":
                    return risk * age
                rate = hits[source] / days_seen[source] if scheduler != "fixed" and adaptive else 0.025
                remaining = (i - due) % N
                horizon = sum(math.exp(-rate*t) for t in range(remaining))
                return risk * (1-math.exp(-rate*age)) * horizon
            ids.append(max((i for i in range(N) if i != due), key=score))
        for i in ids:
            elapsed = day - last[i]
            changed = (raw[i] != stamp[i]) if scheduler == "cosmetic" else (seen[i] != world[i])
            decay = math.exp(-elapsed/72)
            hits[i] = hits[i] * decay + changed
            days_seen[i] = days_seen[i] * decay + elapsed
            seen[i], stamp[i], last[i] = world[i], raw[i], day
            reads += 1
        if world[due] != baseline[due]:
            current.add(due)
        baseline[due] = world[due]
        if day % N == 0:
            if scheduler == "guarded" and previous is not None:
                a, b = len(previous), len(current)
                expected = a*b/N
                variance = a*b*(N-a)*(N-b)/(N*N*(N-1))
                adaptive = len(previous & current) > expected + math.sqrt(variance)
            previous, current = current, set()
        assert day-min(last) < N
        part = 0 if day < switch else 1 if day < switch+72 else 2
        failures[part] += sum(w for i,w in enumerate(RISK) if world[i] != seen[i])
        denom[part] += sum(RISK)
    assert jobs == DAYS//2 and reads == DAYS + DAYS//2
    return [100*a/b for a,b in zip(failures,denom)] + [100*sum(failures)/sum(denom)]


def main():
    for mode in ("switch", "steady", "flat"):
        base = []
        for name in ("fixed", "age", "learn", "shuffle", "cosmetic"):
            guard()
            sample = []
            for seed in range(REPEATS):
                if seed % 4 == 0:
                    guard()
                sample.append(run(seed,mode,name))
            if not base:
                base = sample
            diffs = [s[-1]-b[-1] for s,b in zip(sample,base)]
            print(mode, name, *(f"{statistics.mean(col):.3f}" for col in zip(*sample)),
                  "wins_vs_fixed", sum(x < 0 for x in diffs),
                  "range_pp", f"{min(diffs):.2f}", f"{max(diffs):.2f}", flush=True)


if __name__ == "__main__":
    main()
