"""Test: the evaluation gate scores every consumer, and claims only what it did.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_eval_gate

Beat 3 is called "the gate", and until this module existed the AWS run had no gate in it.
It measured two passes, compared them afterwards, and the console told the audience to go
open an evaluation job that does not exist in AWS mode. `aws_run.eval_gate` closes that:
every consumer is scored against the proposed version BEFORE the governed pass, from the
numbers the current pass already measured.

Three properties carry the beat's honesty, so each is pinned here:

  1. The gate decides from the run's own scores. Move a measured number and the flagged
     list moves with it. A gate whose answer is a constant is a slide.

  2. It judges each consumer on a NAMED metric, and that metric matches the one
     `governed.propose()` uses locally. The two modes disagreed on triage once, affected
     slice against overall accuracy, which would have let the rehearsal and the live run
     flag different workloads for a reason nothing on screen stated.

  3. `enforced` is recorded, and False is the default. Evaluating and blocking are
     different claims. Neither notebook blocks: both print the flagged list and then
     promote in the next cell. The local one at least remediates what it flagged, which
     is why it may pass enforced=True; the AWS one may not.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "local")
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="aim363-gate-test-"))
os.environ["DEMO_STATE_DIR"] = str(_TMP)

from reinvent_demo import aws_run, demo_capture, demo_feed, governed  # noqa: E402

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


def _cur(*, triage_overall: float, triage_affected: float, refund_acc: float,
         chat_acc: float, wrongly: int = 0) -> dict:
    """A current-pass result carrying only the keys the gate reads."""
    return {
        "triage": {"n": 40, "queue_accuracy": triage_overall, "affected_n": 20,
                   "affected_queue_accuracy": triage_affected},
        "refund": {"n": 26, "accuracy": refund_acc, "wrongly_approved": wrongly},
        "chat": {"n": 26, "accuracy": chat_acc},
    }


def _by_consumer(outcome) -> dict:
    return {r.consumer: r for r in outcome.results}


def _clear() -> None:
    for p in demo_capture.DEMO_DIR.glob("gate.*.json"):
        p.unlink()


# --------------------------------------------------------------------------
# 1 -- the decision comes from the measured scores
# --------------------------------------------------------------------------


def test_a_regressed_consumer_is_flagged() -> None:
    g = aws_run.eval_gate(_cur(triage_overall=0.375, triage_affected=0.05,
                               refund_acc=0.346, chat_acc=0.962, wrongly=17))
    check(g.flagged == ["triage", "refund"],
          f"triage and refund are flagged, chat is not (got {g.flagged})")
    check(not g.clean, "so the outcome is not clean")
    check(_by_consumer(g)["chat"].passed, "chat at 96.2% passes a 95% threshold")


def test_a_clean_run_is_reported_clean_not_broken() -> None:
    """A pass where the drift did not reproduce must read as clean, not as a failure."""
    g = aws_run.eval_gate(_cur(triage_overall=1.0, triage_affected=1.0,
                               refund_acc=1.0, chat_acc=1.0))
    check(g.flagged == [], f"nothing is flagged (got {g.flagged})")
    check(g.clean, "and the outcome is clean")


def test_moving_a_measured_score_moves_the_flag() -> None:
    for refund_acc, expect in ((0.30, True), (0.94, True), (0.95, False), (1.0, False)):
        g = aws_run.eval_gate(_cur(triage_overall=1.0, triage_affected=1.0,
                                   refund_acc=refund_acc, chat_acc=1.0))
        flagged = "refund" in g.flagged
        check(flagged == expect,
              f"refund at {refund_acc:.0%} is {'flagged' if expect else 'passed'}")


def test_the_threshold_is_the_one_the_local_gate_uses() -> None:
    g = aws_run.eval_gate(_cur(triage_overall=0.5, triage_affected=0.5,
                               refund_acc=0.5, chat_acc=0.5))
    check(governed.EVAL_GATE_THRESHOLD == 0.95,
          f"the shared threshold is 95% (got {governed.EVAL_GATE_THRESHOLD})")
    # `aws_run` re-exports it because notebook 05 rebinds the name `governed` to a
    # product dict. An alias is fine; a second literal would let the two drift.
    check(aws_run.EVAL_GATE_THRESHOLD is governed.EVAL_GATE_THRESHOLD,
          "aws_run.EVAL_GATE_THRESHOLD is the same object, not a copy")
    src = pathlib.Path(aws_run.__file__).read_text()
    check("EVAL_GATE_THRESHOLD = governed.EVAL_GATE_THRESHOLD" in src,
          "and governed.py stays the only place the number is written")
    everything = sorted(g.flagged)
    check(everything == ["chat", "refund", "triage"],
          f"at 50% every consumer is flagged (got {everything})")


# --------------------------------------------------------------------------
# 2 -- the metric is named, and matches the local gate's choice
# --------------------------------------------------------------------------


def test_triage_is_judged_on_overall_accuracy_like_propose() -> None:
    """`governed.propose()` scores triage on queue accuracy over the eval set.

    The affected slice is the sharper number and belongs in the detail. If the gate
    judged on it instead, a run could flag triage here and pass it locally on identical
    data, with nothing on screen explaining the difference.
    """
    g = aws_run.eval_gate(_cur(triage_overall=0.99, triage_affected=0.05,
                               refund_acc=1.0, chat_acc=1.0))
    tri = _by_consumer(g)["triage"]
    check(tri.metric == "queue_accuracy", f"the metric is named ({tri.metric!r})")
    check(tri.score == 0.99, f"and holds the overall accuracy (got {tri.score})")
    check(tri.passed, "99% overall passes, as it would locally")
    check("5%" in tri.detail and "20 rewritten" in tri.detail,
          f"while the affected slice rides along in the detail ({tri.detail!r})")
    src = pathlib.Path(governed.__file__).read_text()
    check("tri.queue_ok / tri.n" in src,
          "and governed.propose() still scores triage the same way")


def test_every_result_names_its_metric_and_sample_size() -> None:
    g = aws_run.eval_gate(_cur(triage_overall=0.5, triage_affected=0.5,
                               refund_acc=0.5, chat_acc=0.5, wrongly=9))
    for r in g.results:
        check(bool(r.metric), f"{r.consumer} names the metric it was judged on")
        check("over" in r.detail or "tickets" in r.detail,
              f"{r.consumer} states the sample its score came from ({r.detail[:40]!r})")
    check("9 refund(s) wrongly approved" in _by_consumer(g)["refund"].detail,
          "and refund carries the count that makes the number concrete")


def test_the_gate_adds_no_model_calls() -> None:
    """It reads the current pass. An evaluation that re-ran the sample would bill twice.

    Pinned by reading the source: the function takes a result dict and nothing else, so
    it has no client to call with.
    """
    src = pathlib.Path(aws_run.__file__).read_text()
    body = src.split("def eval_gate(")[1].split("\ndef ")[0]
    for forbidden in ("bedrock.", "boto3", "client(", "run_pass(", "invoke"):
        check(forbidden not in body,
              f"eval_gate's body never reaches for {forbidden}")


# --------------------------------------------------------------------------
# 3 -- the artifact records what the gate did, and did not do
# --------------------------------------------------------------------------


def test_capture_defaults_to_not_enforced() -> None:
    _clear()
    g = aws_run.eval_gate(_cur(triage_overall=0.375, triage_affected=0.05,
                               refund_acc=0.346, chat_acc=0.962))
    p = demo_capture.capture_gate(g, threshold=governed.EVAL_GATE_THRESHOLD)
    rec = json.loads(p.read_text())
    check(rec["enforced"] is False,
          "a capture that does not say otherwise records enforced=False")
    check(rec["decision"] == "flagged", "the decision is derived from the flagged list")
    check(rec["flagged"] == ["triage", "refund"], "which it copies verbatim")
    check(rec["moment"] == "gate" and rec["slide"] == 3, "and it is a Beat 3 moment")
    _clear()


def test_scores_are_preformatted_for_the_screen() -> None:
    """The console renders strings. A raw float reached a slide as sixteen digits once."""
    _clear()
    g = aws_run.eval_gate(_cur(triage_overall=0.375, triage_affected=0.05,
                               refund_acc=0.346, chat_acc=0.962))
    rec = json.loads(demo_capture.capture_gate(
        g, threshold=governed.EVAL_GATE_THRESHOLD).read_text())
    fmts = {r["consumer"]: r["score_fmt"] for r in rec["results"]}
    check(fmts["triage"] == "37.5%", f"triage reads {fmts['triage']!r}")
    check(fmts["chat"] == "96.2%", f"chat reads {fmts['chat']!r}")
    check(rec["threshold_fmt"] == "95%", f"the threshold reads {rec['threshold_fmt']!r}")
    for r in rec["results"]:
        check(len(r["score_fmt"]) <= 6, f"{r['consumer']} is short enough for a slide")
    _clear()


def test_a_clean_gate_is_captured_as_clean() -> None:
    _clear()
    g = aws_run.eval_gate(_cur(triage_overall=1.0, triage_affected=1.0,
                               refund_acc=1.0, chat_acc=1.0))
    rec = json.loads(demo_capture.capture_gate(
        g, threshold=governed.EVAL_GATE_THRESHOLD).read_text())
    check(rec["decision"] == "clean" and rec["flagged"] == [],
          "no consumer below the threshold records as clean")
    check(all(r["passed"] for r in rec["results"]), "with every consumer passing")
    _clear()


def _snaps() -> tuple[dict, dict]:
    stale = {f"P-{i}": {"product_id": f"P-{i}", "_version": "v1"} for i in range(3)}
    gov = {f"P-{i}": {"product_id": f"P-{i}", "_version": "v2"} for i in range(3)}
    return stale, gov


def _flagged_gate():
    return aws_run.eval_gate(_cur(triage_overall=0.375, triage_affected=0.0,
                                  refund_acc=0.385, chat_acc=0.962, wrongly=16))


def test_remediation_actions_are_derived_from_the_version_tags() -> None:
    """An action may not claim a switch that did not happen.

    Every loader tags products with `_version`, so what a consumer read is a property of
    the data it was handed. `remediate` compares before against after, which is the only
    reason this screen can say "v1 -> v2" rather than taking a caller's word for it.
    """
    stale, gov = _snaps()
    check(aws_run.snapshot_version(stale) == "v1", "a snapshot reports its own version")
    check(aws_run.snapshot_version(gov) == "v2", "and so does the governed one")
    check(aws_run.snapshot_version({}) == "empty", "an empty snapshot says empty")
    check(aws_run.snapshot_version({"a": {"_version": "v1"}, "b": {"_version": "v2"}})
          .startswith("mixed"), "a mixed snapshot says mixed, not one of the two")
    rem = aws_run.remediate(_flagged_gate(), stale=stale, governed_products=gov)
    by = {a["consumer"]: a for a in rem.actions}
    check(by["triage"]["remediated"] and by["triage"]["from_version"] == "v1"
          and by["triage"]["to_version"] == "v2",
          f"triage switched v1 to v2 ({by['triage']})")
    check(by["refund"]["remediated"], "refund's tool cache was refreshed")
    check(sorted(rem.remediated) == ["refund", "triage"],
          f"and those two are what it reports fixing (got {rem.remediated})")


def test_a_consumer_already_current_is_a_no_op_not_a_fix() -> None:
    """The failure this prevents is a screen claiming credit for changing nothing."""
    _, gov = _snaps()
    rem = aws_run.remediate(_flagged_gate(), stale=gov, governed_products=gov)
    check(rem.remediated == [], f"nothing is reported fixed (got {rem.remediated})")
    for a in rem.actions:
        check(not a["remediated"], f"{a['consumer']} records no change")
        check("already on" in a["reason"] or a["consumer"] == "chat",
              f"{a['consumer']} says why ({a['reason'][:48]!r})")


def test_chat_records_why_it_cannot_be_switched_here() -> None:
    """chat reads the managed index, so its fix is an ingestion job, not an argument.

    Folding chat into the remediated list would claim this notebook re-indexed a
    knowledge base. The asymmetry is real and is part of the point: re-indexing runs on
    a different cadence from handing a model a different snapshot.
    """
    stale, gov = _snaps()
    rem = aws_run.remediate(_flagged_gate(), stale=stale, governed_products=gov)
    chat = next(a for a in rem.actions if a["consumer"] == "chat")
    check(not chat["remediated"], "chat is not counted as remediated")
    check("knowledge base" in chat["reason"] and "notebook 04" in chat["reason"],
          f"and the reason names where its fix lives ({chat['reason'][:60]!r})")
    check(chat["from_version"] == chat["to_version"],
          "with no version switch claimed for it")


def test_the_capture_carries_the_hold_the_approval_and_the_actions() -> None:
    _clear()
    stale, gov = _snaps()
    gate = _flagged_gate()
    held = json.loads(demo_capture.capture_gate(
        gate, threshold=aws_run.EVAL_GATE_THRESHOLD, enforced=True, held=True,
        approved=False).read_text())
    check(held["held"] and not held["approved"],
          "a run that stopped at the gate records held and not approved")
    check(held["actions"] == [] and held["remediated"] == [],
          "with nothing claimed about remediation it never did")
    rem = aws_run.remediate(gate, stale=stale, governed_products=gov)
    done = json.loads(demo_capture.capture_gate(
        gate, threshold=aws_run.EVAL_GATE_THRESHOLD, enforced=True, held=True,
        approved=True, approved_by=rem.approved_by, actions=rem.actions).read_text())
    check(done["held"] and done["approved"], "the approved record carries both")
    check(done["approved_by"] == "data product owner", "and who approved it")
    check(sorted(done["remediated"]) == ["refund", "triage"],
          f"the headline list is derived from the actions (got {done['remediated']})")
    check(len(done["actions"]) == 3, "every consumer has an action row")
    _clear()


def test_the_notebook_holds_the_rollout_until_it_is_approved() -> None:
    """Sequence and dependency, which is what makes the hold real rather than narrated."""
    nb = pathlib.Path("nbsrc/05_aws_consumers_and_drift.py").read_text()
    gate_at = nb.find("gate = aws_run.eval_gate(cur)")
    rem_at = nb.find("rem = aws_run.remediate(")
    gov_at = nb.find("phase=evidence.GOVERNED")
    check(gate_at < rem_at < gov_at,
          f"gate, then approval, then the governed pass (gate {gate_at}, rem {rem_at}, "
          f"gov {gov_at})")
    check("rem = None" in nb, "the gate leaves nothing for the governed pass to read")
    check("if rem is None:" in nb and "raise RuntimeError(" in nb,
          "and the governed cell stops rather than running on an earlier snapshot")
    check("run_pass(rem.products" in nb,
          "the governed pass reads what the approval handed it")
    check("refund_products=rem.refund_products" in nb,
          "including the refund tool's snapshot, so that is withheld too")
    check("held=not gate.clean" in nb,
          "and a clean gate is never recorded as having held anything")


def test_the_local_gate_captures_its_own_outcome() -> None:
    """Both modes write the same artifact, so Beat 3 renders from one shape."""
    src = pathlib.Path(aws_run.scenario.__file__).read_text()
    body = src.split("def run_eval_gate(")[1].split("\ndef ")[0]
    check("capture_gate(" in body, "scenario.run_eval_gate captures its outcome")
    check("enforced=True" in body,
          "and may claim enforcement, because promote() remediates what it flagged")


def test_retrieval_scores_are_formatted_once_and_backfilled() -> None:
    """One definition of the format, and older records get it without an AWS re-run.

    Hundreds of catalog records were captured before `score_fmt` existed, and a presenter
    should not have to re-run a live pass to get a readable number onto a slide. The feed
    backfills them by calling the same function the capture does, so there is no second
    format string to drift.
    """
    check(demo_capture.score_fmt(0.8657054901123047) == "0.87",
          "a long float formats to two decimals")
    for value in (None, "0.9", True, [0.9]):
        check(demo_capture.score_fmt(value) == "",
              f"and a non-number formats to empty, not to a guess ({value!r})")
    payload = {"citations": [{"score": 0.44243523478507996},
                             {"score": None},
                             {"score": 0.1, "score_fmt": "already here"}]}
    demo_feed._backfill_citation_fmt(payload)
    cits = payload["citations"]
    check(cits[0]["score_fmt"] == "0.44", "the feed fills a missing one in")
    check(cits[1]["score_fmt"] == "", "including when there is no score to format")
    check(cits[2]["score_fmt"] == "already here",
          "and never overwrites a value the record already carried")
    feed_src = pathlib.Path(demo_feed.__file__).read_text()
    check("demo_capture.score_fmt(" in feed_src,
          "the feed calls the capture's formatter rather than repeating it")
    check(":.2f" not in feed_src,
          "so the format itself appears in only one module")


def test_the_gate_moment_reaches_the_feed() -> None:
    _clear()
    g = aws_run.eval_gate(_cur(triage_overall=0.375, triage_affected=0.05,
                               refund_acc=0.346, chat_acc=0.962))
    demo_capture.capture_gate(g, threshold=governed.EVAL_GATE_THRESHOLD)
    check("gate" in demo_feed.MOMENTS, "`gate` is a declared feed moment")
    rows = demo_feed.build()["moments"]["gate"]
    check(len(rows) == 1, f"and the feed carries the record ({len(rows)} found)")
    check(rows[0]["results"][0]["consumer"] == "triage",
          "with its per-consumer results intact")
    _clear()


def test_the_notebook_runs_the_gate_before_the_governed_pass() -> None:
    """Sequence is the whole claim. A gate after the promotion is a report."""
    nb = pathlib.Path("nbsrc/05_aws_consumers_and_drift.py").read_text()
    gate_at = nb.find("aws_run.eval_gate(")
    gov_at = nb.find("phase=evidence.GOVERNED")
    cur_at = nb.find("phase=evidence.CURRENT")
    check(gate_at > 0, "notebook 05 runs the gate")
    check(cur_at < gate_at < gov_at,
          f"between the current and governed passes (cur {cur_at}, gate {gate_at}, "
          f"gov {gov_at})")
    check("record_findings(cur, gov, gate, rem)" in nb,
          "hands the gate AND the release to record_findings rather than letting it "
          "recompute either, so the findings and the console panel cannot disagree")
    # Enforcement is derived from the verdict, never hardcoded either way. This read
    # `enforced=False` when the gate only reported; it holds the rollout now, and a
    # clean gate still has to record that it held nothing.
    check("enforced=not gate.clean" in nb,
          "enforcement follows the gate's own verdict")
    check("enforced=True" not in nb and "enforced=False" not in nb,
          "and is not asserted as a constant in either direction")


def main() -> int:
    print("test_eval_gate: scores every consumer, claims only what it did")
    try:
        test_a_regressed_consumer_is_flagged()
        test_a_clean_run_is_reported_clean_not_broken()
        test_moving_a_measured_score_moves_the_flag()
        test_the_threshold_is_the_one_the_local_gate_uses()
        test_triage_is_judged_on_overall_accuracy_like_propose()
        test_every_result_names_its_metric_and_sample_size()
        test_the_gate_adds_no_model_calls()
        test_capture_defaults_to_not_enforced()
        test_scores_are_preformatted_for_the_screen()
        test_a_clean_gate_is_captured_as_clean()
        test_remediation_actions_are_derived_from_the_version_tags()
        test_a_consumer_already_current_is_a_no_op_not_a_fix()
        test_chat_records_why_it_cannot_be_switched_here()
        test_the_capture_carries_the_hold_the_approval_and_the_actions()
        test_the_notebook_holds_the_rollout_until_it_is_approved()
        test_the_local_gate_captures_its_own_outcome()
        test_retrieval_scores_are_formatted_once_and_backfilled()
        test_the_gate_moment_reaches_the_feed()
        test_the_notebook_runs_the_gate_before_the_governed_pass()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all eval-gate checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
