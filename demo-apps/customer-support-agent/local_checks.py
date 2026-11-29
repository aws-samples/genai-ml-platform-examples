#!/usr/bin/env python3
"""Invariants of a materialised demo state. No AWS, no credentials.

Run after the local notebook sequence has produced a state dir:

    DEMO_STATE_DIR=.demo_state-local python3 local_checks.py

`run_local_tests.py` invokes this as its final step. Exit 0 = all checks passed.

What is guarded here, and why each one earned its place:

  * **Glue table LOCATION matches the on-disk layout.** The original defect was invisible
    because every AWS call succeeded -- both tables were registered over an empty S3
    prefix and the catalog looked healthy. A check that needs a live domain to notice is a
    check that runs once a quarter.
  * **The headline scoreboard figures.** The talk quotes them; nothing used to assert
    them. Skipped, not failed, when the inputs that determine them are overridden.
  * **Generated notebooks match nbsrc/.** The .ipynb files are committed artefacts and
    `nbsrc/*.py` is the source of truth; forgetting the rebuild step is easy and silent.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys

# The package writes into whatever DEMO_STATE_DIR points at, and importing config
# creates those directories. Default to the same dir run_local_tests.py uses so a bare
# invocation does not scatter a second state tree.
ROOT = pathlib.Path(__file__).resolve().parent
os.environ.setdefault("DEMO_MODE", "local")
os.environ.setdefault("DEMO_STATE_DIR", str(ROOT / ".demo_state-local"))
sys.path.insert(0, str(ROOT))

import build_notebooks  # noqa: E402  (no third-party deps, no reinvent_demo imports)
from reinvent_demo import aws, config, demo_feed, evidence as ev, source  # noqa: E402

FAILURES: list[str] = []
SKIPPED: list[str] = []
CHECKS = 0


def fail(msg: str) -> None:
    FAILURES.append(msg)
    print(f"  FAIL  {msg}")


def ok(msg: str) -> None:
    print(f"  ok    {msg}")


def skip(msg: str) -> None:
    SKIPPED.append(msg)
    print(f"  skip  {msg}")


# --------------------------------------------------------------------------
# Expected local scoreboard.
#
# These are the figures the talk's Beat-5 slide quotes, and they are fully determined by
# the inputs listed directly below. They are asserted here so a refactor that moves them
# fails the run instead of quietly changing what the slide claims.
#
# To change one deliberately: edit the value here in the same commit as the code change.
# A one-line diff in this table is the audit trail.
# --------------------------------------------------------------------------

# The inputs every number below depends on: (expected default, the env var that overrides it).
#
# The env var matters. There are two different reasons an input can differ from what is
# expected here, and they deserve opposite treatment:
#
#   overridden by env  -> a deliberate experiment (DEMO_SEED=1 to check sensitivity).
#                         The expected values genuinely do not apply. SKIP.
#   the default moved  -> someone edited config.py. That changes what the slide claims,
#                         which is the exact thing this check exists to catch. FAIL.
#
# Treating both as a skip would let a code change to any coefficient pass silently -- which
# is how the first version of this check behaved, until the negative test caught it.
EXPECTED_INPUTS = {
    "seed":                   (20261203, "DEMO_SEED"),
    "n_products":             (1200, "DEMO_N_PRODUCTS"),
    "n_policies":             (12, "DEMO_N_POLICIES"),
    "n_tickets":              (3000, "DEMO_N_TICKETS"),
    "n_customers":            (800, "DEMO_N_CUSTOMERS"),
    "descriptions_rewritten": (500, "DEMO_DESCRIPTIONS_REWRITTEN"),
    "daily_interactions":     (10_000, "DEMO_DAILY_INTERACTIONS"),
    "cost_input_per_1k":      (0.003, "DEMO_COST_INPUT_1K"),
    "cost_output_per_1k":     (0.015, "DEMO_COST_OUTPUT_1K"),
    "cache_read_multiplier":  (0.10, "DEMO_CACHE_READ_MULT"),
    "cache_write_multiplier": (1.25, "DEMO_CACHE_WRITE_MULT"),
    "batch_multiplier":       (0.50, "DEMO_BATCH_MULT"),
    "distilled_cost_ratio":   (0.20, "DEMO_DISTILL_RATIO"),
}

#  metric key                 (current, governed)   None = no record for that phase
EXPECTED_SCOREBOARD = {
    "triage_affected_acc":     (0.0, 100.0),
    "triage_overall_acc":      (84.27, 99.37),
    "chat_affected_acc":       (100.0, 100.0),
    "refund_accuracy":         (64.78, 100.0),
    "refund_wrongly_approved": (398.0, 0.0),
    "answer_consistency":      (12.14, 100.0),
    "drift_detection_time":    (4320.0, 8.0),
    "daily_tokens":            (1594500.0, 1372500.0),
    "daily_cost":              (6.77, 4.2),
    "cache_hit_ratio":         (None, 90.0),
    "source_copy_count":       (3.0, 1.0),
}

# Percentages come from integer ratios and currency from a sum of rounded values, so both
# are stable -- but they are stored as floats, and exact float comparison is a bad habit
# to bake into a guard. Everything else is an integer count and compared exactly.
TOLERANCE = {"%": 0.01, "$": 0.01}


def _actual_inputs() -> dict:
    s, c = config.SIZING, config.COST
    return {
        "seed": s.seed,
        "n_products": s.n_products,
        "n_policies": s.n_policies,
        "n_tickets": s.n_tickets,
        "n_customers": s.n_customers,
        "descriptions_rewritten": config.DESCRIPTIONS_REWRITTEN,
        "daily_interactions": config.DAILY_INTERACTIONS,
        "cost_input_per_1k": c.input_per_1k,
        "cost_output_per_1k": c.output_per_1k,
        "cache_read_multiplier": c.cache_read_multiplier,
        "cache_write_multiplier": c.cache_write_multiplier,
        "batch_multiplier": c.batch_multiplier,
        "distilled_cost_ratio": c.distilled_cost_ratio,
    }


def check_inputs() -> bool:
    """Are the deterministic inputs as expected? Returns whether to assert the values.

    Distinguishes an env override (deliberate experiment -> skip) from a changed default
    (a code change that moves the slide -> fail). Overriding DEMO_SEED to test sensitivity
    must not read as a regression, or the check gets ignored; editing a cost coefficient in
    config.py must not pass, or the check is pointless.
    """
    global CHECKS
    actual = _actual_inputs()
    env_drift, code_drift = {}, {}
    for key, (expected, envvar) in EXPECTED_INPUTS.items():
        if actual[key] == expected:
            continue
        (env_drift if os.environ.get(envvar) else code_drift)[key] = (expected, actual[key])

    if code_drift:
        CHECKS += 1
        detail = ", ".join(f"{k}: {e} -> {a}" for k, (e, a) in sorted(code_drift.items()))
        fail(f"scoreboard inputs changed in code, not by env override ({detail}). Every "
             f"expected figure below is derived from these. If the change is intended, "
             f"update EXPECTED_INPUTS and EXPECTED_SCOREBOARD in the same commit.")
        # Fall through and assert anyway, so the report shows exactly which figures moved.
        return True

    if env_drift:
        detail = ", ".join(f"{k}: expected {e}, got {a}" for k, (e, a) in sorted(env_drift.items()))
        skip(f"scoreboard values not asserted -- inputs overridden by env ({detail})")
        return False
    return True


def check_scoreboard_values() -> None:
    """Assert the headline figures against the recorded evidence."""
    global CHECKS
    if not check_inputs():
        return

    metrics, _ = ev.load_all()
    by_key: dict[str, dict] = {}
    for m in metrics:
        by_key.setdefault(m.key, {})[m.phase] = m

    for key, (exp_cur, exp_gov) in EXPECTED_SCOREBOARD.items():
        CHECKS += 1
        got = by_key.get(key)
        if not got:
            fail(f"scoreboard: metric {key!r} is expected but no record exists. If it was "
                 f"removed on purpose, drop it from EXPECTED_SCOREBOARD.")
            continue
        unit = next(iter(got.values())).unit
        tol = TOLERANCE.get(unit, 0.0)
        bad = []
        for phase, expected in ((ev.CURRENT, exp_cur), (ev.GOVERNED, exp_gov)):
            m = got.get(phase)
            if expected is None:
                if m is not None:
                    bad.append(f"{phase}: expected no record, got {m.value}")
            elif m is None:
                bad.append(f"{phase}: expected {expected}, got no record")
            elif abs(m.value - expected) > tol:
                bad.append(f"{phase}: expected {expected}, got {round(m.value, 4)}")
        if bad:
            fail(f"scoreboard {key}: " + "; ".join(bad))
        else:
            cur = "-" if exp_cur is None else exp_cur
            ok(f"scoreboard {key}: {cur} -> {exp_gov} {unit}".rstrip())


def check_demo_feed() -> None:
    """The UI feed renders the same figures the slide claims, in the same order.

    The demo UI reads `demo_feed.json` rather than running the notebooks, which is the
    only way to stage Beat 1 (chat and triage side by side, at the same time). That makes
    the exporter a path between the evidence records and what an audience sees, and this
    check is what keeps that path honest.

    `check_scoreboard_values` above asserts the RECORDS. This asserts the EXPORT, and the
    gap between them is where a display bug lives: a dropped row, current and governed
    swapped, a raw value lost so the UI has only a formatted string to parse, or a `fmt`
    that no longer matches the `value` beside it. None of those would move a single
    evidence record.

    Built in memory via `demo_feed.build()` on purpose -- it checks the exporter, not a
    `demo_feed.json` left over from an earlier run.
    """
    global CHECKS
    if not check_inputs():
        return

    feed = demo_feed.build()
    rows = {r["key"]: r for r in feed["scoreboard"]["rows"]}

    for key, (exp_cur, exp_gov) in EXPECTED_SCOREBOARD.items():
        CHECKS += 1
        row = rows.get(key)
        if row is None:
            fail(f"demo feed: {key!r} is on the scoreboard but missing from the feed, so "
                 f"the UI would not show it. Check demo_feed.scoreboard().")
            continue
        tol = TOLERANCE.get(row["unit"], 0.0)
        bad = []
        for phase, expected in (("current", exp_cur), ("governed", exp_gov)):
            cell = row[phase]
            if expected is None:
                if cell is not None:
                    bad.append(f"{phase}: expected no cell, got {cell['value']}")
                continue
            if cell is None:
                bad.append(f"{phase}: expected {expected}, got no cell")
                continue
            if abs(cell["value"] - expected) > tol:
                bad.append(f"{phase}: expected {expected}, got {round(cell['value'], 4)}")
                continue
            # The screen shows `fmt`; the guard compares `value`. If those two disagree
            # the check would pass while the slide read something else.
            shown = ev.Metric(key=key, label=row["label"], phase=phase,
                              value=cell["value"], unit=row["unit"]).fmt()
            if cell["fmt"] != shown:
                bad.append(f"{phase}: fmt {cell['fmt']!r} does not render value "
                           f"{cell['value']} (expected {shown!r})")
        if bad:
            fail(f"demo feed {key}: " + "; ".join(bad))
        else:
            cur = "-" if exp_cur is None else exp_cur
            ok(f"demo feed {key}: {cur} -> {exp_gov} {row['unit']}".rstrip())

    # Row order is the slide's argument: correctness first, then drift, tokens, cost.
    # A UI that renders the feed top to bottom inherits this order, so it is pinned here
    # rather than left to whichever order the files happened to load in.
    CHECKS += 1
    feed_order = [r["key"] for r in feed["scoreboard"]["rows"]]
    expected_order = [k for k in ev.SCOREBOARD_ORDER if k in rows]
    extra = [k for k in feed_order if k not in ev.SCOREBOARD_ORDER]
    if feed_order != expected_order + extra:
        fail(f"demo feed: row order {feed_order} does not follow evidence.SCOREBOARD_ORDER "
             f"({expected_order + extra}). The UI renders the feed in order.")
    else:
        ok(f"demo feed: {len(feed_order)} rows in SCOREBOARD_ORDER")

    # A capture or export failure must be visible here, not discovered mid-recording.
    CHECKS += 1
    if feed["read_errors"]:
        detail = "; ".join(f"{e['file']}: {e['reason']}" for e in feed["read_errors"][:4])
        fail(f"demo feed: {len(feed['read_errors'])} artifact(s) could not be read "
             f"({detail})")
    else:
        ok("demo feed: every demo artifact parsed")

    # Moment counts are reported, not asserted: the local rehearsal does not run the AWS
    # app paths that capture them, so zero is normal here and only the AWS run can fill
    # them. Printing the counts is what makes an empty beat noticeable before a recording.
    counts = ", ".join(f"{m} {len(feed['moments'][m])}" for m in demo_feed.MOMENTS)
    ok(f"demo feed: moments captured -- {counts}")

    # No record from another mode may reach a feed. A local-mode stand-in rendered inside
    # a console headed `mode aws` is the one failure this demo cannot afford, so the feed
    # excludes them; this asserts that none slipped through into a moment list.
    CHECKS += 1
    leaked = [p.get("mode") for rows in feed["moments"].values() for p in rows
              if p.get("mode") != feed["mode"]]
    if leaked:
        fail(f"demo feed: {len(leaked)} moment(s) recorded in mode(s) {sorted(set(leaked))} "
             f"reached a feed built in mode {feed['mode']!r}")
    else:
        excluded = len(feed["mode_mismatch"])
        ok(f"demo feed: every moment matches the feed's mode"
           + (f" ({excluded} other-mode record(s) excluded)" if excluded else ""))


def _notebook_cells(nb: dict) -> list[tuple[str, str]]:
    """The part of a notebook that must match its source: each cell's type and text.

    Deliberately ignores execution_count, outputs, and Jupyter-injected cell ids/metadata.
    The invariant this check defends is "the CODE in the committed notebook matches
    nbsrc" -- not "the notebook has never been run". Comparing raw JSON conflated the two:
    running a notebook locally and saving it populates outputs and execution counts, which
    is normal and harmless, but tripped the check as if someone had forgotten to rebuild.
    """
    return [(c["cell_type"], "".join(c["source"])) for c in nb["cells"]]


def check_notebooks_in_sync() -> None:
    """Committed .ipynb code matches nbsrc/. Read-only: never writes to notebooks/.

    Running the checks must not be the thing that fixes the drift they look for, or the
    drift is invisible again. A locally-executed-and-saved notebook stays green as long as
    its code still matches the source.
    """
    global CHECKS
    srcs = sorted((ROOT / "nbsrc").glob("*.py"))
    if not srcs:
        skip("notebook sync: no sources in nbsrc/")
        return
    for src in srcs:
        CHECKS += 1
        dest = ROOT / "notebooks" / (src.stem + ".ipynb")
        if not dest.is_file():
            fail(f"notebook sync: {dest.name} missing -- run: python3 build_notebooks.py")
            continue
        committed = _notebook_cells(json.loads(dest.read_text()))
        generated = _notebook_cells(build_notebooks.notebook_json(src))
        if committed != generated:
            fail(f"notebook sync: {dest.name} code differs from nbsrc/{src.name} "
                 f"-- run: python3 build_notebooks.py")
        else:
            ok(f"notebook sync: {dest.name}")


def check_table_layout(version_dir: pathlib.Path, label: str) -> None:
    """Every Glue table's parquet sits exactly where its LOCATION says it does.

    This is the B1 invariant. `aws.table_location()` is the same function that builds
    the real Glue LOCATION, so this compares production code against the bytes on disk
    rather than re-deriving the path and comparing it with itself.
    """
    global CHECKS
    prefix = config.AWS.governed_prefix("v1")  # the version segment is irrelevant here
    for table in aws.TABLES:
        CHECKS += 1
        loc = aws.table_location(config.AWS.bucket, prefix, table)
        # Recover the version-relative directory from the LOCATION the catalog will use.
        reldir = loc.split(f"{prefix}/", 1)[1].rstrip("/")
        d = version_dir / reldir

        if not d.is_dir():
            fail(f"{label}: {table} LOCATION -> {reldir}/ but that directory does not "
                 f"exist. Glue would register the table over an empty prefix.")
            continue
        files = sorted(p.name for p in d.iterdir() if p.is_file())
        if len(files) != 1:
            fail(f"{label}: {table} LOCATION -> {reldir}/ holds {len(files)} files "
                 f"({files}); a Glue LOCATION must hold only that table's parquet.")
            continue
        expected = pathlib.PurePosixPath(aws.table_relpath(table)).name
        if files[0] != expected:
            fail(f"{label}: {table} LOCATION -> {reldir}/{files[0]}, expected {expected}")
            continue
        ok(f"{label}: {table} -> {reldir}/{files[0]}")


def check_no_stray_parquet(version_dir: pathlib.Path, label: str) -> None:
    """No parquet at the version root -- that was the old, broken layout."""
    global CHECKS
    CHECKS += 1
    stray = sorted(p.name for p in version_dir.glob("*.parquet"))
    if stray:
        fail(f"{label}: parquet at the version root ({stray}). This is the pre-B1 flat "
             f"layout; Glue LOCATION points at tables/<name>/ and would find nothing.")
    else:
        ok(f"{label}: no parquet at the version root")


def check_unstructured_present(version_dir: pathlib.Path, label: str) -> None:
    """The three S3 object collections have something to point at."""
    global CHECKS
    for name, subpath in aws.COLLECTIONS.items():
        CHECKS += 1
        hits = sorted(version_dir.glob(subpath + "*"))
        if not hits:
            fail(f"{label}: collection {name} -> {subpath}* matches nothing")
        else:
            ok(f"{label}: {name} -> {hits[0].name}")


def main() -> int:
    state = config.STATE_DIR
    print(f"state dir: {state}")
    if not state.is_dir():
        print("FAIL  state dir does not exist -- run the notebook sequence first",
              file=sys.stderr)
        return 1

    targets: list[tuple[pathlib.Path, str]] = []
    for ver in (config.DATA_VERSION_BEFORE, config.DATA_VERSION_AFTER):
        d = config.DATA_DIR / ver
        if d.is_dir():
            targets.append((d, f"data/{ver}"))
    for consumer in sorted(config.CONSUMERS):
        d = config.COPIES_DIR / consumer
        if d.is_dir():
            targets.append((d, f"copies/{consumer}"))

    if not targets:
        print("FAIL  no materialised versions found under the state dir", file=sys.stderr)
        return 1

    print("\nB1 -- Glue table LOCATION matches the on-disk layout")
    for d, label in targets:
        check_table_layout(d, label)
        check_no_stray_parquet(d, label)

    print("\nS3 object collections have a target")
    for d, label in targets:
        check_unstructured_present(d, label)

    print("\nB4 -- the headline scoreboard figures")
    check_scoreboard_values()

    print("\nB4 -- the demo UI feed shows those same figures")
    check_demo_feed()

    print("\nB4 -- generated notebooks match nbsrc/")
    check_notebooks_in_sync()

    print("\n" + "=" * 74)
    if FAILURES:
        print(f"FAILED  {len(FAILURES)} of {CHECKS} checks")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    tail = f" ({len(SKIPPED)} skipped)" if SKIPPED else ""
    print(f"all {CHECKS} checks passed{tail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
