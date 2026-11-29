"""One JSON feed for the demo UI: everything the screen shows, nothing it computes.

The AIM363 demo is five minutes of prerecorded screen (talk section 5), and two of its
beats cannot be staged in a notebook at all -- Beat 1 needs chat and triage answering
about the same product *side by side, at the same time*, and notebook cells run one after
another. So the beats get rendered by a UI instead.

That UI must not become a second implementation of the demo. The rule here is:

    the notebooks compute, this module exports, the UI renders.

Nothing in this file derives a figure. `scoreboard()` reads the records `evidence.py`
already wrote and re-emits them; the moment payloads from `demo_capture.py` are passed
through verbatim. The consequence is the point: because the feed's numbers ARE the
evidence records, `local_checks.check_demo_feed()` can assert the feed against
`EXPECTED_SCOREBOARD` and the UI is guarded by the same table that guards the slide. A
feed that computed its own totals would need its own guard, and would eventually disagree
with the notebook it claims to show.

Each scoreboard row carries both `value` (the raw number, for the guard) and `fmt` (the
string `evidence.Metric.fmt` renders, for the screen), so the UI never parses a number out
of a formatted string and never formats one itself.

Written to `config.ARTIFACT_DIR / "demo_feed.json"`, deliberately NOT namespaced: this is
an output artefact like `scoreboard.md`, so overwriting one loses a rendering, not a
billable resource (see `config.state_path`).

Usage:

    python3 -m reinvent_demo.demo_feed            # export, print a summary
    python3 -m reinvent_demo.demo_feed --stdout   # print the feed itself

Honesty rules, same as the rest of the demo: an artifact that cannot be read is reported
in `read_errors` with its reason, never skipped silently and never `except Exception:
pass`. A missing moment is an empty list, not a placeholder.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import pathlib
from dataclasses import asdict
from typing import Any

from . import config, demo_capture, evidence as ev

SCHEMA_VERSION = 1

FEED_PATH = config.ARTIFACT_DIR / "demo_feed.json"

# The demo-moment kinds this feed carries, in the order the talk's beats use them.
# Listed explicitly so a moment that was never captured shows up as an empty list rather
# than vanishing from the feed -- an absent beat should be visible, not invisible.
MOMENTS = ("divergence", "gate", "catalog", "triage", "refund", "orchestration")

# Beat 1 is allowed to come from the local rehearsal, and only Beat 1.
#
# It is a claim about DATA MECHANICS -- one product, two stored versions, two answers --
# which notebook 00 demonstrates deterministically with rule-based consumers. The AWS run
# cannot supply it: its current-state pass routes through the Converse fallback, so every
# route it captures comes from the governed pass and no ticket has two snapshots to
# compare. Notebook 00 is where the two versions are read side by side.
#
# Every other moment stays mode-matched, and this one is tagged `from_rehearsal` so the
# console can label it. The repo's standing line is that local mode is a rehearsal of the
# data mechanics and not model evidence; a data-mechanics beat is exactly what it may be
# used for, PROVIDED the screen says so.
_REHEARSAL_OK = ("divergence",)


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


# --------------------------------------------------------------------------
# Scoreboard: the evidence records, re-emitted with their raw values
# --------------------------------------------------------------------------


def _phase_cell(m: "ev.Metric | None") -> dict | None:
    """One phase of one scoreboard row. None when that phase has no record.

    None and a zero are different things on this board -- `cache_hit_ratio` genuinely has
    no `current` record, because the fragmented world did not cache at all -- so a missing
    phase stays null instead of becoming 0.
    """
    if m is None:
        return None
    return {"value": m.value, "fmt": m.fmt(), "detail": m.detail,
            "mode": m.mode, "ts": m.ts}


def scoreboard() -> dict:
    """The Beat-5 board: `evidence.scoreboard()`'s rows, each with its raw values.

    Order, labels and the improved/regressed note come from `evidence.scoreboard()` --
    the same function that renders the notebook's board -- so the UI cannot drift into a
    different row order or a different reading of what improved. This adds only the raw
    `value` per phase, which the formatted row does not carry.
    """
    sb = ev.scoreboard()
    metrics, _ = ev.load_all()
    by_key: dict[str, dict[str, ev.Metric]] = {}
    for m in metrics:
        by_key.setdefault(m.key, {})[m.phase] = m

    rows = []
    for r in sb["rows"]:
        phases = by_key.get(r["key"], {})
        any_m = next(iter(phases.values()), None)
        rows.append({
            "key": r["key"],
            "label": r["label"],
            "unit": any_m.unit if any_m else "",
            "lower_is_better": bool(any_m.lower_is_better) if any_m else False,
            "note": r["note"],
            "current": _phase_cell(phases.get(ev.CURRENT)),
            "governed": _phase_cell(phases.get(ev.GOVERNED)),
        })
    return {
        "rows": rows,
        "findings": [asdict(f) for f in sb["findings"]],
        "modes": sb["modes"],
    }


# --------------------------------------------------------------------------
# Demo moments: the captured artifacts, passed through
# --------------------------------------------------------------------------


def _rehearsal_dir() -> pathlib.Path | None:
    """Where to look for the Beat-1 rehearsal moment, if anywhere.

    OPT-IN ONLY, via `DEMO_REHEARSAL_STATE_DIR`. There is no default.

    It defaulted to the repo's `.demo_state-local`, which meant any feed quietly pulled
    Beat 1 out of a directory its caller never named. That is the same implicit
    cross-contamination the mode filter exists to stop, and it immediately showed up as
    three test failures in modules that had asked for an empty feed and got a divergence
    record from somewhere else.

    A second directory rather than one shared one, because notebook 00 begins with
    `evidence.reset()`: running it into the AWS state dir would delete the AWS scoreboard.

    Returns None when unset, missing, or the same directory the feed is already reading,
    so a local-mode feed does not scan itself twice.
    """
    override = os.environ.get("DEMO_REHEARSAL_STATE_DIR", "").strip()
    if not override:
        return None
    candidate = pathlib.Path(override) / "artifacts" / "demo"
    if not candidate.is_dir() or candidate.resolve() == demo_capture.DEMO_DIR.resolve():
        return None
    return candidate


def _read_moments(errors: list[dict], mismatched: list[dict]) -> dict[str, list[dict]]:
    """Load every `demo_capture` artifact, grouped by moment, oldest first.

    Payloads are passed through unchanged. An unreadable or unrecognised file is recorded
    in `errors` with its reason and its name, so a UI showing nothing for a beat can say
    why rather than looking like the beat never ran.

    A record whose own `mode` disagrees with this run's mode is EXCLUDED and listed in
    `mismatched`. One state dir accumulates records from whatever ran against it, and the
    credential-free test modules exercise the app functions with fakes -- a fake endpoint,
    a stubbed retrieve -- which means an aws-mode state dir can hold local-mode records
    with names like `qwen3-triage-fake` in them. Including those would put a rule-based
    stand-in on screen inside a console that says `mode aws`, which is the one thing the
    rest of this demo is built to prevent. Excluding and counting them means a beat with
    no genuine records says so.
    """
    out: dict[str, list[dict]] = {m: [] for m in MOMENTS}
    for path in sorted(demo_capture.DEMO_DIR.glob("*.json")):
        try:
            payload = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            errors.append({"file": path.name, "reason": f"{type(exc).__name__}: {exc}"[:200]})
            continue
        if not isinstance(payload, dict):
            errors.append({"file": path.name, "reason": "not a JSON object"})
            continue
        moment = payload.get("moment")
        if moment not in out:
            errors.append({"file": path.name,
                           "reason": f"unknown moment {moment!r}; known: {list(MOMENTS)}"})
            continue
        recorded_mode = payload.get("mode")
        if recorded_mode != config.MODE:
            if moment not in _REHEARSAL_OK:
                mismatched.append({"file": path.name, "moment": moment,
                                   "recorded_mode": recorded_mode,
                                   "feed_mode": config.MODE})
                continue
            # Carried, and tagged so the console cannot show it as part of the live run.
            payload["from_rehearsal"] = True
        payload["_file"] = path.name
        _backfill_citation_fmt(payload)
        out[moment].append(payload)
    # Beat 1 only, from the rehearsal tree, and only when this run has none of its own.
    # A live divergence record always wins; this is a fallback, not an override.
    rehearsal = _rehearsal_dir()
    if rehearsal is not None:
        for moment in _REHEARSAL_OK:
            if out.get(moment):
                continue
            for path in sorted(rehearsal.glob(f"{moment}.*.json")):
                try:
                    payload = json.loads(path.read_text())
                except (OSError, json.JSONDecodeError) as exc:
                    errors.append({"file": f"{rehearsal.name}/{path.name}",
                                   "reason": f"{type(exc).__name__}: {exc}"[:200]})
                    continue
                if not isinstance(payload, dict) or payload.get("moment") != moment:
                    continue
                payload["_file"] = path.name
                payload["from_rehearsal"] = payload.get("mode") != config.MODE
                payload["_source_dir"] = str(rehearsal)
                out[moment].append(payload)

    for rows in out.values():
        rows.sort(key=lambda p: str(p.get("ts", "")))
    return out


def cap_moments(feed: dict, keep: int = 6) -> dict:
    """Return a copy of the feed carrying at most `keep` records from each END of every
    moment list, with the true counts preserved.

    The console renders ONE record per beat: one divergence, one gate, one catalog answer.
    A live run captures hundreds -- 258 catalog records at ~9 KB each is 2.35 MB of the
    3.61 MB feed -- and every one of them was inlined into a 3.5 MB HTML file that gets
    committed and does not delta-compress, so each rebuild stored another full copy.

    Both ends, because the selectors read from both: Beat 2 takes the first catalog record
    in feed order, Beat 1 and Beat 3 take the newest divergence and gate. Keeping only one
    end would silently change which record a beat displays, and keeping both is immune to
    a selector changing later.

    `moment_counts` carries what was actually captured, so the console's "Records: catalog
    258" line stays true. Rendering fewer is a size decision; reporting fewer would be a
    false statement about the run.
    """
    out = dict(feed)
    moments = feed.get("moments") or {}
    counts = {k: len(v) for k, v in moments.items()}
    capped: dict[str, list] = {}
    for name, rows in moments.items():
        if len(rows) <= keep * 2:
            capped[name] = list(rows)
            continue
        head, tail = rows[:keep], rows[-keep:]
        seen, picked = set(), []
        for r in head + tail:
            marker = id(r)
            if marker not in seen:
                seen.add(marker)
                picked.append(r)
        capped[name] = picked
    out["moments"] = capped
    out["moment_counts"] = counts
    # The index Beat 1's fallback scans, already ordered most-divergent first.
    div = feed.get("triage_divergence") or []
    out["triage_divergence"] = div[:keep * 2]
    out["capped"] = {"keep_per_end": keep,
                     "note": "moments trimmed for file size; moment_counts holds what the "
                             "run captured"}
    return out


def _backfill_citation_fmt(payload: dict) -> None:
    """Give older catalog records the formatted score the console renders.

    `demo_capture.capture_catalog_citation` writes `score_fmt` now, but hundreds of
    records predate the field and a presenter should not have to re-run an AWS pass to
    get a readable number on a slide. The format itself lives in `demo_capture.score_fmt`
    so there is one definition, not two that can drift.

    Only ever adds a missing key. A record that carries its own value keeps it.
    """
    cits = payload.get("citations")
    if not isinstance(cits, list):
        return
    for cit in cits:
        if isinstance(cit, dict) and "score_fmt" not in cit:
            cit["score_fmt"] = demo_capture.score_fmt(cit.get("score"))


def triage_divergence(triage_rows: list[dict]) -> list[dict]:
    """An index over the triage records: which tickets were routed from two snapshots.

    This is how the UI finds its Beat-1 ticket. A full run routes each sampled ticket
    twice, once from the stale private copy and once from the governed product, and
    `demo_capture` keys those records by the class the snapshot stated -- so a ticket with
    two records is a ticket whose snapshots disagreed.

    A regrouping, not a measurement: every field below is copied from a record, the list
    is ordered most-divergent first, and nothing is inferred about which route was
    correct. The gold answer is deliberately not available here (see
    `demo_capture._TICKET_FIELDS`), so the UI shows two answers and the scoreboard says
    which one the data supports.
    """
    by_ticket: dict[str, list[dict]] = {}
    for row in triage_rows:
        tid = str(row.get("ticket_id", "") or "")
        if not tid:
            continue
        by_ticket.setdefault(tid, []).append(row)

    out = []
    for tid, rows in by_ticket.items():
        routes = []
        for r in sorted(rows, key=lambda x: str(x.get("ts", ""))):
            indexed = r.get("indexed") or {}
            decision = r.get("decision") or {}
            routes.append({
                "return_class": indexed.get("return_class", ""),
                "description": indexed.get("description", ""),
                "indexed_present": indexed.get("present", True),
                "queue": decision.get("queue", ""),
                "priority": decision.get("priority", ""),
                "policy_citation": decision.get("policy_citation", ""),
                "decided": bool(r.get("decided")),
                "parse_reason": r.get("parse_reason", ""),
                "endpoint_name": r.get("endpoint_name", ""),
                "ts": r.get("ts", ""),
                "file": r.get("_file", ""),
            })
        classes = {r["return_class"] for r in routes}
        queues = {r["queue"] for r in routes if r["queue"]}
        out.append({
            "ticket_id": tid,
            "product_id": str(rows[0].get("product_id", "") or ""),
            "ticket": rows[0].get("ticket", {}),
            "snapshot_classes": sorted(classes),
            "routes": routes,
            # Both are recorded facts about the records: the snapshots stated different
            # classes, and the model returned different queues. The second can be false
            # while the first is true -- a model that routes a rewritten product the same
            # way either way -- and that is worth seeing, not hiding.
            "classes_differ": len(classes) > 1,
            "queues_differ": len(queues) > 1,
        })
    out.sort(key=lambda d: (not d["queues_differ"], not d["classes_differ"], d["ticket_id"]))
    return out


# --------------------------------------------------------------------------
# Build / export
# --------------------------------------------------------------------------


def build() -> dict[str, Any]:
    """Assemble the feed. Reads the state dir; writes nothing."""
    errors: list[dict] = []
    mismatched: list[dict] = []
    moments = _read_moments(errors, mismatched)
    return {
        "schema": SCHEMA_VERSION,
        "generated_at": _now(),
        "mode": config.MODE,
        "namespace": config.NAMESPACE,
        # Where every number above came from, so a viewer can go check it. The UI prints
        # this; it is the difference between a console that cites its sources and one that
        # looks like a mockup.
        "source": {
            "state_dir": str(config.STATE_DIR),
            "evidence_dir": str(config.EVIDENCE_DIR),
            "demo_dir": str(demo_capture.DEMO_DIR),
        },
        "scoreboard": scoreboard(),
        "moments": moments,
        "triage_divergence": triage_divergence(moments["triage"]),
        "read_errors": errors,
        # Records found in the state dir but made in a different mode. Kept as data so
        # the count is visible: a beat that looks empty should be traceable to the
        # records that were set aside, not left a mystery.
        "mode_mismatch": mismatched,
    }


def export(path: pathlib.Path | str | None = None) -> pathlib.Path:
    """Write the feed as JSON and return the path."""
    dest = pathlib.Path(path) if path else FEED_PATH
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(build(), indent=2, default=str))
    return dest


def summary(feed: dict) -> str:
    """A few lines a notebook can print after exporting, naming what the feed holds."""
    sb = feed["scoreboard"]
    counts = ", ".join(f"{m} {len(feed['moments'][m])}" for m in MOMENTS)
    diverged = sum(1 for d in feed["triage_divergence"] if d["classes_differ"])
    lines = [
        f"mode               : {feed['mode']}"
        + (f"  (namespace {feed['namespace']})" if feed["namespace"] else ""),
        f"scoreboard rows    : {len(sb['rows'])}  findings {len(sb['findings'])}"
        f"  modes {sb['modes']}",
        f"demo moments       : {counts}",
        f"triage divergence  : {diverged} of {len(feed['triage_divergence'])} tickets "
        f"routed from two different snapshot classes",
    ]
    if feed["read_errors"]:
        lines.append(f"read errors        : {len(feed['read_errors'])} "
                     f"(listed in the feed's read_errors)")
    if feed["mode_mismatch"]:
        by_mode: dict[str, int] = {}
        for m in feed["mode_mismatch"]:
            by_mode[str(m["recorded_mode"])] = by_mode.get(str(m["recorded_mode"]), 0) + 1
        detail = ", ".join(f"{n} from mode={mode}" for mode, n in sorted(by_mode.items()))
        lines.append(f"excluded           : {len(feed['mode_mismatch'])} record(s) made in "
                     f"another mode ({detail}). The credential-free tests write these; "
                     f"they are not from your run.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=None, help=f"output path (default {FEED_PATH})")
    ap.add_argument("--stdout", action="store_true", help="print the feed, write nothing")
    args = ap.parse_args(argv)

    feed = build()
    if args.stdout:
        print(json.dumps(feed, indent=2, default=str))
        return 0
    dest = export(args.out)
    print(f"wrote {dest}")
    print(summary(feed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
