"""Test: the AWS run records the data-architecture findings, and measures consistency.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_aws_findings

Two gaps this closes, both found while pointing the demo console at a real run.

  1. An aws-mode state dir held metrics and no findings at all (measured: 28 and 0). The
     qualitative rows come from `scenario.py`, which only the local notebooks drive, so
     the live board had the numbers and none of the architecture argument they are
     evidence for.

  2. Notebook 05 wrote `answer_consistency` governed as the literal 100.0. Reading one
     source does not by itself prove two models answered the same way, so the agreement
     is now measured between chat and refund.

The honesty line this module defends: a finding may only claim what the run established.
Both modes now run an evaluation gate before promotion, so both may say a gate flagged a
consumer. Only the local one acts on the flag, because `promote(remediate=True)` retrains
what the gate failed; in AWS mode notebook 04 had already pointed the governed backends at
the new version, so the flag is a recorded decision and not the cause of the fix. The
governed `drift_detection` finding is therefore PARTIAL in AWS mode. If it ever reads GOOD,
or its detail starts claiming the gate blocked something, a gate with teeth nobody built
has appeared on a slide.
"""

from __future__ import annotations

import contextlib
import io
import os
import pathlib
import shutil
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "local")
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="aim363-findings-test-"))
os.environ["DEMO_STATE_DIR"] = str(_TMP)

from reinvent_demo import aws_run, config, evidence as ev, governed  # noqa: E402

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


def _pass(*, triage_aff: float, refund_acc: float, chat_acc: float,
          agree: float, n: int = 10, undetermined: int = 0) -> dict:
    """A run_pass-shaped result, carrying only the keys record_findings reads."""
    return {
        "triage": {"n": 40, "queue_accuracy": triage_aff, "affected_n": n,
                   "affected_queue_accuracy": triage_aff},
        "refund": {"n": n, "accuracy": refund_acc, "wrongly_approved": 0},
        "chat": {"n": n, "accuracy": chat_acc},
        "consistency": {"n": n, "agreement_rate": agree, "undetermined": undetermined},
    }


def _record(cur: dict, gov: dict) -> None:
    """record_findings echoes each row, which is what the notebook wants and what makes
    this module's output unreadable. Swallow the echo here only."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        aws_run.record_findings(cur, gov)


def _findings() -> dict:
    _, findings = ev.load_all()
    return {(f.key, f.phase): f for f in findings}


# --------------------------------------------------------------------------
# 1 -- the four findings exist, in both phases
# --------------------------------------------------------------------------


def test_all_four_findings_are_recorded_for_both_phases() -> None:
    ev.reset()
    _record(
        _pass(triage_aff=0.05, refund_acc=0.31, chat_acc=1.0, agree=0.12),
        _pass(triage_aff=1.0, refund_acc=1.0, chat_acc=1.0, agree=1.0))
    got = _findings()
    for key in ("source_copies", "freshness_coordination", "drift_detection",
                "answer_consistency"):
        for phase in (ev.CURRENT, ev.GOVERNED):
            check((key, phase) in got, f"{key} recorded for phase {phase}")
    check(all(f.mode == config.MODE for f in got.values()),
          "every finding carries the run's mode")


def test_outcomes_read_the_right_way_round() -> None:
    """The fragmented phase is BAD, the governed phase is not."""
    ev.reset()
    _record(
        _pass(triage_aff=0.05, refund_acc=0.31, chat_acc=1.0, agree=0.12),
        _pass(triage_aff=1.0, refund_acc=1.0, chat_acc=1.0, agree=1.0))
    got = _findings()
    check(got[("source_copies", ev.CURRENT)].outcome == ev.BAD, "copies: current is BAD")
    check(got[("source_copies", ev.GOVERNED)].outcome == ev.GOOD,
          "copies: governed is GOOD")
    check(got[("answer_consistency", ev.CURRENT)].outcome == ev.BAD,
          "consistency: 12% agreement is BAD")
    check(got[("answer_consistency", ev.GOVERNED)].outcome == ev.GOOD,
          "consistency: 100% agreement is GOOD")


# --------------------------------------------------------------------------
# 2 -- no claim beyond what the run established
# --------------------------------------------------------------------------


def test_governed_drift_finding_is_partial_because_the_gate_does_not_block() -> None:
    """A gate now runs here. It still does not stop anything, and must not say it does.

    `aws_run.eval_gate` scores every consumer before the governed pass, so the evaluation
    is real and the finding may say so. Enforcement is the part that is still missing:
    notebook 04 pointed the governed backends at the new version before this notebook
    started, so the flag is not what caused the remediation. PARTIAL is the vocabulary
    for that, and GOOD would put a blocking gate on a slide.
    """
    ev.reset()
    _record(
        _pass(triage_aff=0.05, refund_acc=0.31, chat_acc=1.0, agree=0.12),
        _pass(triage_aff=1.0, refund_acc=1.0, chat_acc=1.0, agree=1.0))
    f = _findings()[("drift_detection", ev.GOVERNED)]
    check(f.outcome == ev.PARTIAL,
          f"governed drift_detection is PARTIAL, not GOOD (got {f.outcome})")
    check("does not block" in f.detail,
          f"and says the gate does not stop the promotion ({f.detail[:70]!r})")
    check("triage" in f.detail and "refund" in f.detail,
          "while naming the workloads the run measured below the threshold")
    check(f"{governed.EVAL_GATE_THRESHOLD:.0%}" in f.detail,
          "against the same threshold the local gate uses")
    # The words that would overclaim. "blocked" and "prevented" describe enforcement
    # this run does not have, and "before rollout" belongs to the claim, not the detail.
    for word in ("blocked", "prevented", "stopped the"):
        check(word not in f.detail.lower(),
              f"and never claims it {word} anything ({f.detail[:50]!r})")


def test_flagged_set_comes_from_the_measured_scores() -> None:
    """Change the measured accuracy and the named workloads change with it."""
    ev.reset()
    _record(
        _pass(triage_aff=1.0, refund_acc=0.30, chat_acc=1.0, agree=1.0),
        _pass(triage_aff=1.0, refund_acc=1.0, chat_acc=1.0, agree=1.0))
    detail = _findings()[("drift_detection", ev.GOVERNED)].detail
    check("'refund'" in detail, f"only refund is below the threshold ({detail[:80]!r})")
    check("'triage'" not in detail, "triage at 100% is not named")


def _snaps() -> tuple[dict, dict]:
    stale = {f"P-{i}": {"product_id": f"P-{i}", "_version": "v1"} for i in range(3)}
    gov = {f"P-{i}": {"product_id": f"P-{i}", "_version": "v2"} for i in range(3)}
    return stale, gov


def test_a_held_and_released_gate_reads_good() -> None:
    """Once the gate holds the rollout and the release fixes what it flagged, GOOD.

    This finding was PARTIAL unconditionally, which was right while the gate only
    reported. It contradicted the panel directly above it on the same screen as soon as
    the gate started withholding the governed pass.
    """
    stale, gov = _snaps()
    cur = _pass(triage_aff=0.0, refund_acc=0.31, chat_acc=0.96, agree=0.15)
    cur["triage"]["queue_accuracy"] = 0.35
    gate = aws_run.eval_gate(cur)
    rem = aws_run.remediate(gate, stale=stale, governed_products=gov)
    ev.reset()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        aws_run.record_findings(cur, _pass(triage_aff=1.0, refund_acc=1.0, chat_acc=1.0,
                                           agree=1.0), gate, rem)
    f = _findings()[("drift_detection", ev.GOVERNED)]
    check(f.outcome == ev.GOOD, f"the governed finding reads GOOD (got {f.outcome})")
    check("held the rollout" in f.detail, f"and says it held ({f.detail[:60]!r})")
    check("remediated every one of them" in f.detail,
          "and that the release fixed everything it flagged")


def test_a_flagged_consumer_that_cannot_be_fixed_keeps_it_partial() -> None:
    """chat's index is an ingestion job, so a flagged chat is a gate that cannot finish.

    The failure this prevents is a GOOD row standing over an action list that says one
    consumer was left on the old version.
    """
    stale, gov = _snaps()
    cur = _pass(triage_aff=0.0, refund_acc=0.31, chat_acc=0.80, agree=0.15)
    cur["triage"]["queue_accuracy"] = 0.35
    gate = aws_run.eval_gate(cur)
    check("chat" in gate.flagged, f"chat at 80% is flagged (got {gate.flagged})")
    rem = aws_run.remediate(gate, stale=stale, governed_products=gov)
    ev.reset()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        aws_run.record_findings(cur, _pass(triage_aff=1.0, refund_acc=1.0, chat_acc=1.0,
                                           agree=1.0), gate, rem)
    f = _findings()[("drift_detection", ev.GOVERNED)]
    check(f.outcome == ev.PARTIAL, f"the finding stays PARTIAL (got {f.outcome})")
    check("but not ['chat']" in f.detail, f"and names who was left ({f.detail[:90]!r})")
    check("knowledge base" in f.detail, "with the reason it could not be fixed here")


def test_a_clean_gate_is_good_without_having_blocked_anything() -> None:
    """A gate that finds nothing is a working gate, not a gate that failed to act."""
    cur = _pass(triage_aff=1.0, refund_acc=1.0, chat_acc=1.0, agree=1.0)
    gate = aws_run.eval_gate(cur)
    check(gate.clean, "the gate is clean")
    stale, gov = _snaps()
    ev.reset()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        aws_run.record_findings(cur, cur, gate,
                                aws_run.remediate(gate, stale=stale, governed_products=gov))
    f = _findings()[("drift_detection", ev.GOVERNED)]
    check(f.outcome == ev.GOOD, f"which reads GOOD (got {f.outcome})")
    check("cleared every consumer" in f.detail, f"and says so ({f.detail[:60]!r})")
    check("held" not in f.detail, "without claiming it held anything")


def test_the_finding_names_exactly_what_the_gate_flagged() -> None:
    """One decision, one owner: the finding may not recompute the threshold itself.

    `record_findings` used to derive its own below-threshold list, and it graded triage
    on the affected slice while `governed.propose()` graded it on overall accuracy. Both
    were defensible; having two was not, because the local rehearsal and the AWS run
    could flag different workloads for a reason nothing on screen stated.
    """
    cur = _pass(triage_aff=0.05, refund_acc=0.31, chat_acc=1.0, agree=0.12)
    # Overall queue accuracy clears the threshold while the affected slice does not.
    # Whichever metric the gate judges on, the finding has to agree with it.
    cur["triage"]["queue_accuracy"] = 0.99
    gate = aws_run.eval_gate(cur)
    ev.reset()
    _record(cur, _pass(triage_aff=1.0, refund_acc=1.0, chat_acc=1.0, agree=1.0))
    detail = _findings()[("drift_detection", ev.GOVERNED)].detail
    check(str(gate.flagged) in detail,
          f"the finding names the gate's own flagged list {gate.flagged} ({detail[:80]!r})")
    check("triage" not in detail.split("flagged")[1].split(";")[0],
          "triage at 99% overall is not flagged, matching governed.propose()'s metric")


def test_consistency_finding_reports_the_measured_rate() -> None:
    ev.reset()
    _record(
        _pass(triage_aff=0.05, refund_acc=0.31, chat_acc=1.0, agree=0.4, n=25),
        _pass(triage_aff=1.0, refund_acc=1.0, chat_acc=1.0, agree=0.92, n=25))
    got = _findings()
    check("40% of 25" in got[("answer_consistency", ev.CURRENT)].detail,
          f"current: {got[('answer_consistency', ev.CURRENT)].detail!r}")
    gov = got[("answer_consistency", ev.GOVERNED)]
    check("92% of 25" in gov.detail, f"governed: {gov.detail!r}")
    check(gov.outcome == ev.BAD,
          "92% agreement is below the gate threshold, so it is BAD not GOOD")


def test_consistency_bands_are_three_wide() -> None:
    """Total agreement is GOOD, above the threshold is PARTIAL, below it is BAD.

    Measured through run_pass on the rule-based stand-ins, the governed phase agrees on
    95% rather than 100%. Two bands would render that as the fragmented-world failure,
    sitting beside a current-phase 15% on the closing slide.
    """
    for agree, expected, why in ((1.0, ev.GOOD, "total agreement"),
                                 (0.95, ev.PARTIAL, "at the gate threshold"),
                                 (0.97, ev.PARTIAL, "above the threshold, not total"),
                                 (0.94, ev.BAD, "below the threshold"),
                                 (0.15, ev.BAD, "the fragmented-world rate")):
        ev.reset()
        r = _pass(triage_aff=1.0, refund_acc=1.0, chat_acc=1.0, agree=agree)
        _record(r, r)
        got = _findings()[("answer_consistency", ev.GOVERNED)].outcome
        check(got == expected, f"{agree:.0%} agreement is {expected} ({why}); got {got}")


def test_unmeasurable_consistency_is_partial_not_assumed() -> None:
    """No comparable pair means no claim, in either direction."""
    ev.reset()
    empty = _pass(triage_aff=1.0, refund_acc=1.0, chat_acc=1.0, agree=0.0, n=0)
    _record(empty, empty)
    f = _findings()[("answer_consistency", ev.GOVERNED)]
    check(f.outcome == ev.PARTIAL, f"outcome is PARTIAL (got {f.outcome})")
    check("not measured" in f.detail, f"and says so ({f.detail[:60]!r})")


def test_unreadable_pairs_are_excluded_and_reported() -> None:
    """Two answers that could not be read are not agreement."""
    ev.reset()
    r = _pass(triage_aff=1.0, refund_acc=1.0, chat_acc=1.0, agree=1.0, n=8,
              undetermined=3)
    _record(r, r)
    detail = _findings()[("answer_consistency", ev.GOVERNED)].detail
    check("3 pair(s) unreadable" in detail, f"the excluded pairs are named ({detail!r})")
    check("of 8 affected" in detail, "and the rate is over the comparable pairs only")


def test_copies_detail_comes_from_the_declared_versions() -> None:
    ev.reset()
    r = _pass(triage_aff=1.0, refund_acc=1.0, chat_acc=1.0, agree=1.0)
    _record(r, r)
    detail = _findings()[("source_copies", ev.CURRENT)].detail
    for consumer, ver in aws_run.scenario.CURRENT_COPY_VERSION.items():
        check(f"{consumer}={ver}" in detail, f"{consumer}={ver} is named in {detail!r}")
    check("2 stale" in detail, "and the count of stale copies is stated")
    check(config.DATA_VERSION_AFTER in
          _findings()[("source_copies", ev.GOVERNED)].detail,
          "the governed detail names the version every consumer reads")


def main() -> int:
    print("test_aws_findings: architecture findings and measured consistency, aws mode")
    try:
        test_all_four_findings_are_recorded_for_both_phases()
        test_outcomes_read_the_right_way_round()
        test_governed_drift_finding_is_partial_because_the_gate_does_not_block()
        test_flagged_set_comes_from_the_measured_scores()
        test_a_held_and_released_gate_reads_good()
        test_a_flagged_consumer_that_cannot_be_fixed_keeps_it_partial()
        test_a_clean_gate_is_good_without_having_blocked_anything()
        test_the_finding_names_exactly_what_the_gate_flagged()
        test_consistency_finding_reports_the_measured_rate()
        test_consistency_bands_are_three_wide()
        test_unmeasurable_consistency_is_partial_not_assumed()
        test_unreadable_pairs_are_excluded_and_reported()
        test_copies_detail_comes_from_the_declared_versions()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all aws-findings checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
