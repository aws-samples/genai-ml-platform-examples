"""Test: a Glue table that imports as managed is not published as unmanaged.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_managed_table_race

`import_managed_tables` starts the project's Glue data source run, waits for a terminal
status, then resolves each table's managed asset id. A terminal run status does not mean
the assets it created are in the DataZone SEARCH index: that index is eventually
consistent. Looking once was a race, and it lost per table rather than wholesale.

Observed on a real run under a fresh namespace: the run imported both triage_labels and
customer_profiles, the search returned only the first, so the caller hand-built an
UNMANAGED duplicate of the second. Two assets then carried that name, and the unmanaged
one is the one that gets published. A subscriber to an unmanaged asset receives no Lake
Formation grant, which makes the slide's claim that every asset is managed false for that
table, and nothing in the output said so: the warning blamed the data source and the
caller's role, both of which were correct the whole time.

So this module pins the polling, and pins the two things that make the failure legible
when it is real: the reason is recorded as data, and the notebook's warning distinguishes
"some tables imported" (timing, re-run) from "none did" (setup).
"""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "aws")
os.environ.setdefault("DEMO_STATE_DIR",
                      str(pathlib.Path(tempfile.gettempdir()) / f"aim363-race-{os.getpid()}"))

ROOT = pathlib.Path(__file__).resolve().parent.parent

from reinvent_demo import aws  # noqa: E402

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


TABLES = ["aim363_x_triage_labels", "aim363_x_customer_profiles"]


class _Runs:
    """A data source whose run always succeeds."""

    def start_data_source_run(self, **kwargs):
        return {"id": "run-1"}

    def get_data_source_run(self, **kwargs):
        return {"status": "SUCCESS"}


class _Lagging(aws.GovernedProductAWS):
    """A product whose search index reveals the second table only after `appears_on`.

    Models the real behaviour: one table is searchable straight away and the other is
    not, which is why the bug showed up as a single unmanaged asset rather than as a
    wholesale failure.
    """

    def __init__(self, appears_on: int):
        self.appears_on = appears_on
        self.searches = 0
        self.notes: list[str] = []
        self.domain, self.project, self.database = "d", "p", "db"
        self.dz = _Runs()

    def _note(self, where, exc, extra=""):
        self.notes.append(f"{where}|{exc}|{extra}")

    def _find_glue_data_source(self):
        return "ds-1"

    def _resolve_managed_table_assets(self, tables):
        self.searches += 1
        found = {TABLES[0]: {"id": "a1", "managed": True}}
        if self.searches >= self.appears_on:
            found[TABLES[1]] = {"id": "a2", "managed": True}
        return found


def test_a_lagging_asset_is_waited_for() -> None:
    gp = _Lagging(appears_on=3)
    out = gp.import_managed_tables(TABLES, tries=6, delay=0)
    check(sorted(out["assets"]) == sorted(TABLES),
          f"both tables resolve once the index catches up ({sorted(out['assets'])})")
    check(gp.searches == 3, f"after exactly as many searches as it took ({gp.searches})")
    check(not gp.notes, "and nothing is recorded as a failure")


def test_the_common_case_costs_one_search() -> None:
    """Polling must not slow down the run that was already fine."""
    gp = _Lagging(appears_on=1)
    out = gp.import_managed_tables(TABLES, tries=6, delay=0)
    check(gp.searches == 1, f"one search when both are already indexed ({gp.searches})")
    check(len(out["assets"]) == 2, "and both resolve")


def test_a_table_that_never_appears_is_reported_not_hidden() -> None:
    """Give up, return what resolved, and say which did not and for how long it waited."""
    gp = _Lagging(appears_on=99)
    out = gp.import_managed_tables(TABLES, tries=4, delay=0)
    check(sorted(out["assets"]) == [TABLES[0]],
          "the resolved table is still returned, so one failure is not total")
    check(any("resolve" in n for n in gp.notes),
          f"the shortfall is recorded as data ({gp.notes[-1][:60] if gp.notes else 'nothing'})")
    note = gp.notes[-1]
    check(TABLES[1] in note, "naming the table that never appeared")
    check("tries" in note, "and how long it waited, so the number is auditable")


def test_the_notebook_warning_distinguishes_timing_from_setup() -> None:
    """The old warning asserted a cause, and was wrong the first time it fired.

    Both of the causes it named -- no Glue data source, caller not the project role --
    fail EVERY table. A partial failure therefore rules them out, and the count is what
    tells the two situations apart.
    """
    nb = (ROOT / "nbsrc" / "04_aws_setup_and_publish.py").read_text()
    block = nb.split("did NOT import as managed", 1)[1][:1400]
    check("len(unmanaged_tables) < len(steps[\"tables\"])" in block,
          "the warning branches on whether SOME tables imported")
    check("eventually consistent" in block,
          "the partial case names the real cause")
    check("Re-running this notebook" in block, "and what to do about it")
    check("points at the setup rather than at timing" in block,
          "while the total case still points at the data source and the role")
    check("no Lake Formation access on subscription" in block,
          "and the consequence of publishing over an unmanaged asset is stated")


def main() -> int:
    print("test_managed_table_race: a managed import is not published as unmanaged")
    test_a_lagging_asset_is_waited_for()
    test_the_common_case_costs_one_search()
    test_a_table_that_never_appears_is_reported_not_hidden()
    test_the_notebook_warning_distinguishes_timing_from_setup()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all managed-table-race checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
