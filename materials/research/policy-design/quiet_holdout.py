"""Run the independent 64-stream panel with the adaptive switch declared in advance."""
from pathlib import Path
import runpy
import statistics

engine = runpy.run_path(str(Path(__file__).resolve().with_name("quiet_sources.py")))
REPEATS, run, guard = (engine[name] for name in ("REPEATS", "run", "guard"))


def main():
    for mode in ("switch", "steady", "flat"):
        base = []
        for name in ("fixed", "learn", "guarded", "shuffle", "cosmetic"):
            guard()
            sample = []
            for seed in range(REPEATS, 2*REPEATS):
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
