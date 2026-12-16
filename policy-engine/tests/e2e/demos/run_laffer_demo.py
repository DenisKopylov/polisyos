from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def main() -> int:
    repo_root = Path(__file__).resolve().parents[3]
    script = repo_root / "tools" / "research" / "demos" / "run_laffer_demo.py"
    completed = subprocess.run([sys.executable, str(script)], cwd=repo_root, check=False)
    return int(completed.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
