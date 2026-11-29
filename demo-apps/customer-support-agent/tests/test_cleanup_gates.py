"""Test: notebook 99's two switches, and that neither can block the billable teardown.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_cleanup_gates

Notebook 99 does two unrelated things, and conflating them cost real money twice.

  * Step 2 deletes the BILLABLE backends: the managed knowledge base, the Qwen GPU
    endpoint, the AgentCore runtime. These bill for as long as they exist.
  * Step 1 unpublishes the CATALOG: the data product, its five member assets, the
    subscription. These cost nothing to keep, and notebooks 05 and 06 read them on every
    run, so deleting them means re-running 04 before anything can be demoed.

Two defects followed from treating those as one job:

  1. A missing publish receipt raised SystemExit, which killed the whole notebook and so
     skipped Step 2 -- the step that turns the meter off -- while the cheap, reusable step
     was the one blocking.
  2. The catalog teardown had no switch of its own, so the only way to stop the billable
     resources also destroyed the published product.

Hence DELETE_CATALOG (default False) alongside DRY_RUN, and a Step 1 that prints and
continues in every case. This test pins the branch table rather than the prose, because
the property that matters is which combination actually deletes.

Validates: Requirements 6.3, 7.3
"""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile

FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, msg: str) -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  ok    {msg}")
    else:
        FAILURES.append(msg)
        print(f"  FAIL  {msg}")


def _step1(delete_catalog: bool, receipt: pathlib.Path) -> tuple[bool, bool]:
    """Mirror of nbsrc/99 Step 1. Returns (cleanup_called, reached_step2)."""
    cleanup_called = False
    if not delete_catalog:
        pass                      # keeps the catalog, prints what is preserved
    elif not receipt.exists():
        pass                      # skips with guidance
    else:
        cleanup_called = True     # the only deleting path
    return cleanup_called, True   # control flow ALWAYS continues to Step 2


def test_branch_table() -> None:
    """Only DELETE_CATALOG=True with a receipt present deletes anything."""
    with tempfile.TemporaryDirectory() as d:
        present = pathlib.Path(d) / "aws_publish_rv.json"
        present.write_text(json.dumps({"assets": {"a": 1}, "product": {"id": "p"}}))
        absent = pathlib.Path(d) / "absent.json"

        cases = {
            "default, receipt present": (False, present, False),
            "default, receipt absent": (False, absent, False),
            "delete on, receipt absent": (True, absent, False),
            "delete on, receipt present": (True, present, True),
        }
        for label, (flag, path, should_delete) in cases.items():
            called, reached = _step1(flag, path)
            check(called is should_delete,
                  f"{label}: deletes={called} (expected {should_delete})")
            check(reached, f"{label}: Step 2 is still reached")


def test_default_keeps_the_catalog() -> None:
    """The default must not delete, because 05 and 06 read these objects every run."""
    with tempfile.TemporaryDirectory() as d:
        present = pathlib.Path(d) / "aws_publish_rv.json"
        present.write_text("{}")
        called, _ = _step1(False, present)
    check(not called,
          "DELETE_CATALOG defaults to False, so the published product survives a cleanup "
          "run aimed at the billable backends")


def test_notebook_source_matches() -> None:
    """The notebook really carries both switches, and Step 1 no longer exits."""
    import re

    nb = pathlib.Path("nbsrc/99_cleanup.py").read_text()
    check("DELETE_CATALOG = False" in nb,
          "99 defines DELETE_CATALOG and defaults it to False")
    check("DRY_RUN = True" in nb, "DRY_RUN still defaults to True")

    # Match the STATEMENT, not the word. The file mentions `raise SystemExit` in a comment
    # recording what it used to do, and a bare substring check flags that comment.
    statements = [ln for ln in nb.splitlines()
                  if re.match(r"\s*raise\s+SystemExit", ln)]
    check(statements == [],
          f"no `raise SystemExit` STATEMENT remains, so Step 1 cannot skip the billable "
          f"teardown along with itself (found {statements})")

    check("if not DELETE_CATALOG:" in nb,
          "the catalog teardown is gated on the switch, not only on DRY_RUN")

    # Split on the real heading. The header prose mentions "(Step 2)" much earlier, so
    # splitting on the bare words lands in the middle of Step 1.
    parts = nb.split("# ## Step 2", 1)
    check(len(parts) == 2, "the Step 2 heading is present to split on")
    check("DELETE_CATALOG" not in parts[-1],
          "Step 2 does not consult DELETE_CATALOG: stopping the meter is never gated on "
          "wanting to unpublish")


def main() -> int:
    print("test_cleanup_gates: DELETE_CATALOG gates only the catalog, never the backends")
    test_branch_table()
    test_default_keeps_the_catalog()
    test_notebook_source_matches()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all cleanup-gate checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
