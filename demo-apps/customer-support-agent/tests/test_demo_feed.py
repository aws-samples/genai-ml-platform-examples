"""Test: the triage capture and the UI feed, which together stage Beat 1.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_demo_feed

Beat 1 of the talk puts chat and triage on screen together, answering about the SAME
product from different snapshots. A notebook cannot do that -- cells run one after the
other -- so the beat is rendered by a UI reading `demo_feed.json`.

That introduces two new ways to be dishonest on a slide, and this module pins both shut:

  1. A capture that overwrites itself. The same ticket is routed twice in a full run, once
     from the stale copy and once from the governed product. If both records land on one
     filename there is only ever one pane, and the beat silently becomes a single answer.
  2. A feed that invents or loses a figure. The UI must render the evidence records, so
     the export has to preserve the raw value, keep current and governed on the right
     sides, and format from the value it carries.

Also pinned: no gold value reaches a display artifact. The whole point of Beat 1 is that
the audience sees two model answers and the scoreboard says which the data supports; a
capture carrying the right answer would let a UI quietly grade for itself.

Validates the demo-feed guard in local_checks.check_demo_feed.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "local")
# A private state dir: this module writes capture artifacts, and it must not mix them
# into (or delete) a real run's .demo_state. Set before importing config, which reads it
# at import time and creates the directories as a side effect.
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="aim363-feed-test-"))
os.environ["DEMO_STATE_DIR"] = str(_TMP)

from reinvent_demo import config, demo_capture, demo_feed, evidence as ev  # noqa: E402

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


def _reset() -> None:
    for p in demo_capture.DEMO_DIR.glob("*.json"):
        p.unlink()
    ev.reset()


def _ticket(tid: str = "T-1") -> dict:
    return {"ticket_id": tid, "ticket_ts": "2026-09-23T14:00:00Z", "channel": "chat",
            "intent": "return_intent", "product_id": "P-10004",
            "product_name": "Nimbus Speaker 1004", "customer_id": "C-1",
            "customer_tier": "gold", "repeat_contact_count": 1,
            "weeks_since_order": 2, "transcript": "I want to send back my Nimbus Speaker."}


def _product(cls: str) -> dict:
    return {"product_id": "P-10004", "name": "Nimbus Speaker 1004", "category": "audio",
            "season": "2026-FW", "return_class": cls,
            "description": f"The Nimbus Speaker 1004 is a audio item for the 2026-FW "
                           f"season. Built for everyday use. Class {cls}."}


def _route(cls: str, queue: str, *, decided: bool = True) -> None:
    """Capture one triage route from a snapshot that stated `cls`."""
    decision = ({"queue": queue, "priority": "P2", "policy_citation": "RP-2026-01#1.1"}
                if decided else None)
    demo_capture.capture_triage_route(
        _ticket(), demo_capture.indexed_product_from(_product(cls)), decision,
        raw_text=json.dumps(decision) if decided else "I think maybe returns?",
        parse_reason="" if decided else "not a bare JSON object",
        endpoint_name="aim363-triage-qwen-pool")


# --------------------------------------------------------------------------
# 1 -- the capture keeps both panes
# --------------------------------------------------------------------------


def test_two_snapshots_produce_two_records() -> None:
    """The defect this key exists to prevent: one ticket, two snapshots, one file."""
    _reset()
    _route("standard_30d", "returns_standard")   # the stale private copy
    _route("final_sale", "returns_final_sale")   # the governed product

    files = sorted(p.name for p in demo_capture.DEMO_DIR.glob("triage.*.json"))
    check(len(files) == 2, f"two snapshots of one ticket write two records ({files})")
    check(all("T-1" in f for f in files), "both records are keyed by the ticket id")
    check(any("final_sale" in f for f in files) and any("standard_30d" in f for f in files),
          "and each filename carries the class the snapshot stated")


def test_identical_snapshots_collapse_to_one_record() -> None:
    """When the snapshots agree there is no divergence, so one record is correct."""
    _reset()
    _route("standard_30d", "returns_standard")
    _route("standard_30d", "returns_standard")
    files = list(demo_capture.DEMO_DIR.glob("triage.*.json"))
    check(len(files) == 1, f"agreeing snapshots write one record, not two ({len(files)})")


def test_missing_snapshot_is_absence_not_a_default() -> None:
    """No row for the product: recorded as absent, never as a returnable class."""
    indexed = demo_capture.indexed_product_from(None)
    check(indexed.present is False, "a missing product record is present=False")
    check(indexed.return_class == "", "and states no return class")
    check(indexed.return_class not in config.RETURN_CLASSES,
          "so it cannot be read as one of the real classes")


def test_unreadable_answer_is_recorded_as_unreadable() -> None:
    """An answer that does not satisfy the contract carries no inferred queue."""
    _reset()
    _route("final_sale", "returns_final_sale", decided=False)
    payload = json.loads(next(demo_capture.DEMO_DIR.glob("triage.*.json")).read_text())
    check(payload["decided"] is False, "decided is False")
    check(payload["decision"] == {}, "no queue is invented for an unreadable answer")
    check(payload["parse_reason"] != "", f"and the reason is data ({payload['parse_reason']})")
    check(payload["raw_text"] != "", "with what the model actually said kept verbatim")


def test_no_gold_reaches_a_display_artifact() -> None:
    """A capture must not carry the right answer -- the scoreboard says that, not the UI."""
    _reset()
    gold_keys = {"refund_eligible", "gold", "correct", "expected"}
    # Ask for the capture with a ticket that has had gold stapled onto it, the way a
    # future refactor might.
    tricky = _ticket() | {"refund_eligible": True, "gold": {"queue": "returns_final_sale"}}
    demo_capture.capture_triage_route(
        tricky, demo_capture.indexed_product_from(_product("final_sale")),
        {"queue": "returns_standard", "priority": "P2",
         "policy_citation": "RP-2026-01#1.1"})
    payload = json.loads(next(demo_capture.DEMO_DIR.glob("triage.*.json")).read_text())
    leaked = gold_keys & set(payload["ticket"])
    check(not leaked, f"the recorded ticket carries no gold field (leaked: {leaked})")
    check("transcript" in payload["ticket"], "but it does carry the transcript to show")


# --------------------------------------------------------------------------
# 2 -- the feed exports what the notebooks recorded
# --------------------------------------------------------------------------


def test_feed_pairs_the_divergent_ticket_first() -> None:
    """The UI finds its Beat-1 ticket at the top of triage_divergence."""
    _reset()
    _route("standard_30d", "returns_standard")
    _route("final_sale", "returns_final_sale")
    demo_capture.capture_triage_route(
        _ticket("T-2"), demo_capture.indexed_product_from(_product("standard_30d")),
        {"queue": "returns_standard", "priority": "P3",
         "policy_citation": "RP-2026-01#1.1"})

    feed = demo_feed.build()
    div = feed["triage_divergence"]
    check(div and div[0]["ticket_id"] == "T-1",
          f"the ticket routed two ways sorts first ({[d['ticket_id'] for d in div]})")
    check(div[0]["classes_differ"] and div[0]["queues_differ"],
          "and is marked as differing in both snapshot class and returned queue")
    check(div[0]["snapshot_classes"] == ["final_sale", "standard_30d"],
          f"with both classes listed ({div[0]['snapshot_classes']})")
    t2 = next(d for d in div if d["ticket_id"] == "T-2")
    check(not t2["classes_differ"], "a single-snapshot ticket is not marked divergent")
    check(len(div[0]["routes"]) == 2, "the divergent ticket carries both routes")


def test_feed_carries_value_and_matching_fmt() -> None:
    """Each cell has the raw number for a guard and the rendered string for the screen."""
    _reset()
    ev.metric("daily_cost", "Cost per day", ev.CURRENT, 6.77, unit="$",
              lower_is_better=True, echo=False)
    ev.metric("daily_cost", "Cost per day", ev.GOVERNED, 4.20, unit="$",
              lower_is_better=True, echo=False)

    row = {r["key"]: r for r in demo_feed.build()["scoreboard"]["rows"]}["daily_cost"]
    check(row["current"]["value"] == 6.77 and row["governed"]["value"] == 4.20,
          "raw values survive the export, on the right sides")
    check(row["current"]["fmt"] == "$6.77" and row["governed"]["fmt"] == "$4.20",
          f"formatted as the notebook formats them ({row['current']['fmt']} -> "
          f"{row['governed']['fmt']})")
    check(row["unit"] == "$" and row["lower_is_better"] is True,
          "with the unit and direction the delta note depends on")
    # evidence._delta_note states the SIZE of the improvement (+38%), not the signed
    # change in the number (-38%). The feed passes that string through rather than
    # re-deriving it, so the UI cannot read the direction the other way round.
    check(row["note"] == "improved +38%", f"and evidence's own note ({row['note']!r})")


def test_absent_phase_stays_null_and_is_not_a_zero() -> None:
    """cache_hit_ratio has no `current` record: the fragmented world did not cache."""
    _reset()
    ev.metric("cache_hit_ratio", "Cache hit ratio", ev.GOVERNED, 90.0, unit="%", echo=False)
    row = {r["key"]: r for r in demo_feed.build()["scoreboard"]["rows"]}["cache_hit_ratio"]
    check(row["current"] is None, "the missing phase is null")
    check(row["governed"]["value"] == 90.0, "and the recorded phase is present")


def test_feed_row_order_follows_the_slide() -> None:
    """Correctness first, then drift, tokens, cost -- not file-load order."""
    _reset()
    for key, label in (("daily_cost", "Cost per day"),
                       ("refund_accuracy", "Refund accuracy"),
                       ("triage_overall_acc", "Triage accuracy")):
        ev.metric(key, label, ev.GOVERNED, 1.0, echo=False)
    order = [r["key"] for r in demo_feed.build()["scoreboard"]["rows"]]
    check(order == ["triage_overall_acc", "refund_accuracy", "daily_cost"],
          f"rows follow evidence.SCOREBOARD_ORDER ({order})")


def test_unreadable_artifact_is_reported_not_skipped() -> None:
    """A beat showing nothing must be able to say why."""
    _reset()
    (demo_capture.DEMO_DIR / "triage.T-9.broken.json").write_text("{not json")
    (demo_capture.DEMO_DIR / "mystery.X.json").write_text('{"moment": "mystery"}')
    feed = demo_feed.build()
    reasons = {e["file"]: e["reason"] for e in feed["read_errors"]}
    check(len(reasons) == 2, f"both unreadable files are reported ({sorted(reasons)})")
    check(any("JSONDecodeError" in r for r in reasons.values()),
          "the malformed file names its decode error")
    check(any("unknown moment" in r for r in reasons.values()),
          "and the unrecognised moment names itself")
    check(all(len(v) == 0 for v in feed["moments"].values()),
          "neither leaks into a moment list")


def test_other_mode_records_are_excluded_and_counted() -> None:
    """A local-mode stand-in must not surface in a console headed `mode aws`.

    One state dir accumulates whatever ran against it, and the credential-free test
    modules drive the app functions with fakes. Measured on the real `.demo_state`: 470
    of 543 captured moments were local-mode test records, including a triage route whose
    endpoint was literally named `qwen3-triage-fake`. Paired into Beat 1 they would have
    put a rule-based answer on screen beside a live one.
    """
    _reset()
    _route("final_sale", "returns_final_sale")            # mode=local, matches this run
    path = next(demo_capture.DEMO_DIR.glob("triage.*.json"))
    other = json.loads(path.read_text())
    other["mode"] = "aws"                                  # a record from the other mode
    other["endpoint_name"] = "a-real-endpoint"
    (demo_capture.DEMO_DIR / "triage.T-OTHER.final_sale.json").write_text(json.dumps(other))

    feed = demo_feed.build()
    check(len(feed["moments"]["triage"]) == 1,
          f"only the matching-mode record is carried ({len(feed['moments']['triage'])})")
    check(all(p["mode"] == feed["mode"] for p in feed["moments"]["triage"]),
          "every carried moment matches the feed's mode")
    check(len(feed["mode_mismatch"]) == 1, "the other-mode record is counted, not dropped")
    mm = feed["mode_mismatch"][0]
    check(mm["recorded_mode"] == "aws" and mm["feed_mode"] == "local",
          f"naming both modes ({mm['recorded_mode']} vs {mm['feed_mode']})")
    check(mm["file"] == "triage.T-OTHER.final_sale.json", "and the file it came from")
    check("another mode" in demo_feed.summary(feed),
          "the summary says records were excluded")


def test_every_known_moment_is_present_as_a_key() -> None:
    """An uncaptured beat is an empty list, so it is visible as missing."""
    _reset()
    feed = demo_feed.build()
    check(set(feed["moments"]) == set(demo_feed.MOMENTS),
          f"all four moments are keys ({sorted(feed['moments'])})")
    check(all(v == [] for v in feed["moments"].values()),
          "each empty when nothing was captured")


def test_feed_names_where_its_numbers_came_from() -> None:
    """Provenance on screen is what separates a console from a mockup."""
    feed = demo_feed.build()
    src = feed["source"]
    check(str(config.EVIDENCE_DIR) == src["evidence_dir"],
          "the feed names the evidence dir it read")
    check(str(demo_capture.DEMO_DIR) == src["demo_dir"], "and the demo artifact dir")
    check(feed["mode"] == config.MODE, f"and the mode the records were made in ({feed['mode']})")
    check(feed["schema"] == demo_feed.SCHEMA_VERSION, "and its own schema version")


def test_export_writes_an_unnamespaced_artifact() -> None:
    """A rendering, not a receipt: overwriting one loses a view, not a resource."""
    _reset()
    dest = demo_feed.export()
    check(dest.is_file(), f"export writes {dest.name}")
    check(dest.name == "demo_feed.json",
          f"unnamespaced, per the config.state_path rule ({dest.name})")
    check(json.loads(dest.read_text())["schema"] == demo_feed.SCHEMA_VERSION,
          "and the file parses back")


def main() -> int:
    print("test_demo_feed: the triage capture and the UI feed behind Beat 1")
    try:
        test_two_snapshots_produce_two_records()
        test_identical_snapshots_collapse_to_one_record()
        test_missing_snapshot_is_absence_not_a_default()
        test_unreadable_answer_is_recorded_as_unreadable()
        test_no_gold_reaches_a_display_artifact()
        test_feed_pairs_the_divergent_ticket_first()
        test_feed_carries_value_and_matching_fmt()
        test_absent_phase_stays_null_and_is_not_a_zero()
        test_feed_row_order_follows_the_slide()
        test_unreadable_artifact_is_reported_not_skipped()
        test_other_mode_records_are_excluded_and_counted()
        test_every_known_moment_is_present_as_a_key()
        test_feed_names_where_its_numbers_came_from()
        test_export_writes_an_unnamespaced_artifact()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all demo-feed checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
