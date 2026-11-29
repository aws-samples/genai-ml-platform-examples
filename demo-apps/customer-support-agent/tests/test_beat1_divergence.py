"""Test: Beat 1's example actually disagrees, and the record says so.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_beat1_divergence

Beat 1 is "same product, two different answers". Notebook 00 selected the first
`affected_tickets` entry, which landed on P-10582, a warranty_only to hazmat_no_ship
rewrite. Both of those classes are non-refundable, so chat and refund both answered "not
refundable" and the beat demonstrated two IDENTICAL answers:

    versions differ: True   agree: True
      chat    RAG index                 v2  verdict=False
      refund  product_lookup tool cache v1  verdict=False

The cause is that a rewrite always changes the triage ROUTE, because the queue is keyed on
the class, while the refund verdict is `class == REFUNDABLE_CLASS`. A change between two
non-refundable classes moves the class and leaves the verdict alone. Measured on the demo
data: 500 rewritten products, 431 flip the verdict, 69 do not.

So `affected_tickets` stays as it is -- it is the right slice for triage accuracy -- and
`refund_verdict_flipped` is the narrower one Beat 1 needs.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "local")
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="aim363-beat1-test-"))
os.environ["DEMO_STATE_DIR"] = str(_TMP)

from reinvent_demo import config, demo_capture, source  # noqa: E402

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


V1 = source.generate(config.DATA_VERSION_BEFORE)
V2 = source.generate(config.DATA_VERSION_AFTER)
P1 = {p["product_id"]: p for p in V1.products}
P2 = {p["product_id"]: p for p in V2.products}
R = config.REFUNDABLE_CLASS


# --------------------------------------------------------------------------


def test_every_selected_ticket_really_flips_the_verdict() -> None:
    flipped = source.refund_verdict_flipped(V1, V2)
    check(len(flipped) > 0, f"the selector returns tickets ({len(flipped)})")
    bad = []
    for tid in flipped:
        t = next(x for x in V2.tickets if x["ticket_id"] == tid)
        pid = t["product_id"]
        if (P1[pid]["return_class"] == R) == (P2[pid]["return_class"] == R):
            bad.append(tid)
    check(not bad, f"every one flips the refund verdict ({len(bad)} that do not)")
    check(all(next(x for x in V2.tickets if x["ticket_id"] == tid)["intent"]
              == "return_intent" for tid in flipped),
          "and all are return-intent, since no other intent asks for a refund")


def test_it_is_narrower_than_affected_tickets() -> None:
    """Both slices are needed: triage changes even when the verdict does not."""
    affected = set(source.affected_tickets(V2))
    flipped = set(source.refund_verdict_flipped(V1, V2))
    check(flipped < affected, "the flipped set is a strict subset of the affected set")
    only_affected = affected - flipped
    check(len(only_affected) > 0,
          f"{len(only_affected)} affected tickets do NOT flip the verdict, which is why "
          f"the first one was the wrong pick")
    # And those are exactly the non-refundable-to-non-refundable rewrites.
    bad = []
    for tid in only_affected:
        pid = next(x for x in V2.tickets if x["ticket_id"] == tid)["product_id"]
        if P1[pid]["return_class"] == R or P2[pid]["return_class"] == R:
            bad.append(tid)
    check(not bad,
          "each of them moved between two non-refundable classes, as expected")


def test_the_old_selection_was_genuinely_broken() -> None:
    """Pin the defect, so nobody reverts to the simpler selector."""
    affected = set(source.affected_tickets(V2))
    first = next(t for t in V2.tickets
                 if t["ticket_id"] in affected and t["intent"] == "return_intent")
    pid = first["product_id"]
    was, now = P1[pid]["return_class"], P2[pid]["return_class"]
    check((was == R) == (now == R),
          f"the first affected ticket ({first['ticket_id']}, {was} -> {now}) does NOT "
          f"flip the verdict, so it showed two identical answers")
    check(first["ticket_id"] not in set(source.refund_verdict_flipped(V1, V2)),
          "and the new selector excludes it")


def test_notebook_00_uses_the_narrower_selector() -> None:
    nb = pathlib.Path("nbsrc/00_current_state.py").read_text()
    check("source.refund_verdict_flipped(v1, v2)" in nb,
          "notebook 00 selects on the flipped set")
    check("t[\"ticket_id\"] in set(affected)" not in nb,
          "and no longer picks the first merely-affected ticket")
    check("demo_capture.capture_divergence(" in nb,
          "and records the comparison so the console can render the beat")


def test_capture_computes_agreement_rather_than_asserting_it() -> None:
    disagree = demo_capture.capture_divergence(
        "P-1", {"ticket_id": "T-1", "product_id": "P-1"},
        demo_capture.AppAnswer(app="chat", reads="RAG index", source_version="v2",
                               verdict=False, detail="hazmat"),
        demo_capture.AppAnswer(app="refund", reads="tool cache", source_version="v1",
                               verdict=True, detail="within window"))
    import json
    d = json.loads(disagree.read_text())
    check(d["agree"] is False, "two different verdicts record agree=False")
    check(d["versions_differ"] is True, "and the differing source versions are recorded")
    check(d["left"]["source_version"] == "v2" and d["right"]["source_version"] == "v1",
          "each side carries the version IT read, which is the explanation")


def test_an_unreadable_verdict_is_neither_agreement_nor_disagreement() -> None:
    import json
    p = demo_capture.capture_divergence(
        "P-2", {"ticket_id": "T-2", "product_id": "P-2"},
        demo_capture.AppAnswer(app="chat", reads="RAG index", source_version="v2",
                               verdict=None),
        demo_capture.AppAnswer(app="refund", reads="tool cache", source_version="v1",
                               verdict=True))
    d = json.loads(p.read_text())
    check(d["agree"] is None,
          "an unreadable verdict makes agreement None, not False")


def test_no_gold_reaches_the_beat1_record() -> None:
    """The record shows two answers; the scoreboard says which the data supports."""
    import json
    tricky = {"ticket_id": "T-3", "product_id": "P-3", "refund_eligible": True,
              "gold": {"queue": "returns_specialist"}, "transcript": "refund please"}
    p = demo_capture.capture_divergence(
        "P-3", tricky,
        demo_capture.AppAnswer(app="chat", reads="x", source_version="v2", verdict=False),
        demo_capture.AppAnswer(app="refund", reads="y", source_version="v1", verdict=True))
    d = json.loads(p.read_text())
    leaked = {"refund_eligible", "gold"} & set(d["ticket"])
    check(not leaked, f"no gold field reaches the record (leaked: {leaked})")
    check("transcript" in d["ticket"], "but the transcript is kept for the screen")


def main() -> int:
    print("test_beat1_divergence: the example has to actually disagree")
    try:
        test_every_selected_ticket_really_flips_the_verdict()
        test_it_is_narrower_than_affected_tickets()
        test_the_old_selection_was_genuinely_broken()
        test_notebook_00_uses_the_narrower_selector()
        test_capture_computes_agreement_rather_than_asserting_it()
        test_an_unreadable_verdict_is_neither_agreement_nor_disagreement()
        test_no_gold_reaches_the_beat1_record()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all Beat-1 divergence checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
