#!/usr/bin/env python3
"""Run the notebook sequence locally, in order, in DEMO_MODE=local.

The Kiro-side test: executes every notebook source as a plain script in a fresh
subprocess, in demo order, and fails loudly on the first error. No Jupyter, no AWS.

    python run_local_tests.py            # clean state, run the sequence
    python run_local_tests.py --keep     # keep existing state
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent
SRC = ROOT / "nbsrc"
STATE = ROOT / ".demo_state-local"

ORDER = [
    "00_current_state.py",
    "01_governed_solution.py",
    "02_cost_levers.py",
    "03_scoreboard.py",
]


def main() -> int:
    keep = "--keep" in sys.argv
    if not keep and STATE.exists():
        shutil.rmtree(STATE)
        print(f"cleared {STATE}")

    env = dict(os.environ)
    env["DEMO_MODE"] = "local"
    env["DEMO_STATE_DIR"] = str(STATE)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")

    failures = []
    for name in ORDER:
        path = SRC / name
        if not path.exists():
            print(f"SKIP  {name} (not present yet)")
            continue
        print("\n" + "=" * 74)
        print(f"RUN   {name}")
        print("=" * 74)
        t0 = time.time()
        proc = subprocess.run(
            [sys.executable, str(path)], cwd=ROOT, env=env, capture_output=True, text=True
        )
        dt = time.time() - t0
        sys.stdout.write(proc.stdout)
        if proc.returncode != 0:
            sys.stderr.write(proc.stderr)
            failures.append(name)
            print(f"\nFAIL  {name}  ({dt:.1f}s)")
            break
        print(f"\nOK    {name}  ({dt:.1f}s)")

    print("\n" + "=" * 74)
    if failures:
        print(f"FAILED: {failures}")
        return 1
    print("all present notebook sources executed cleanly in DEMO_MODE=local")

    # Structural invariants of what the sequence just materialised. Separate process so
    # this runner stays free of package imports (and of config's directory side effect).
    checks = ROOT / "local_checks.py"
    if checks.exists():
        print("\n" + "=" * 74)
        print("RUN   local_checks.py")
        print("=" * 74)
        proc = subprocess.run(
            [sys.executable, str(checks)], cwd=ROOT, env=env, capture_output=True, text=True
        )
        sys.stdout.write(proc.stdout)
        if proc.returncode != 0:
            sys.stderr.write(proc.stderr)
            print("\nFAIL  local_checks.py")
            return 1

    sc = STATE / "scoreboard.md"
    if sc.exists():
        print(f"\n--- {sc.relative_to(ROOT)} ---")
        print(sc.read_text())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
