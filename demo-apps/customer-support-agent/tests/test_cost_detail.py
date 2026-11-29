"""Test: every projected cost row carries the tokens it was computed from.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_cost_detail

A projected dollar figure is unauditable on its own. The refund row on the closing board
read "$0.91 -> $3.21, regressed -253%" with an empty detail, sitting on a screen of green
rows, which says "governance tripled this cost". It did not. Investigating it took reading
four modules and solving for the token split from the recorded unit cost, and the answer
was that the governed refund path runs a two-turn tool-use loop with a three times higher
answer cap, output bills at five times input, and the model thinks out loud. Running the
same loop against the stale snapshot would cost the same.

So every cost row now states its measured token profile, and the refund row names the
driver. Two properties hold that up:

  1. The profile comes from the measured `Usage`, so it moves when the measurement does
     and cannot be left behind stating last run's numbers.

  2. The five-times multiple is read from `config.COST`, not written into the sentence. A
     price change in config cannot leave this row asserting the old ratio.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "local")
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="aim363-cost-detail-"))
os.environ["DEMO_STATE_DIR"] = str(_TMP)

from reinvent_demo import aws_run, config, costs, evidence as ev  # noqa: E402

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


def _usage(inp: int, out: int, turns: int = 1) -> costs.Usage:
    return costs.Usage(system_tokens=0, context_tokens=inp, input_tokens=0,
                       output_tokens=out, turns=turns)


# --------------------------------------------------------------------------
# 1 -- the profile is the measurement
# --------------------------------------------------------------------------


def test_every_priced_row_states_its_tokens() -> None:
    for workload in ("refund", "triage", "chat"):
        phase = ev.CURRENT
        detail = aws_run._cost_detail(workload, phase, _usage(243, 12))
        check("243 in + 12 out" in detail,
              f"{workload} {phase}: the row states its token profile ({detail[:48]!r})")


def test_the_profile_follows_the_measurement() -> None:
    """Different usage, different sentence. A fixed string would go stale silently."""
    a = aws_run._cost_detail("triage", ev.GOVERNED, _usage(500, 40))
    b = aws_run._cost_detail("triage", ev.GOVERNED, _usage(620, 85))
    check("500 in + 40 out" in a and "620 in + 85 out" in b,
          "the sentence carries whichever profile it was handed")
    check(a != b, "so two different measurements cannot read the same")


def test_large_counts_are_readable_on_a_projector() -> None:
    detail = aws_run._cost_detail("triage", ev.GOVERNED, _usage(1234567, 8901))
    check("1,234,567 in + 8,901 out" in detail,
          f"thousands separators are applied ({detail[:40]!r})")


# --------------------------------------------------------------------------
# 2 -- the ratio is read, not asserted
# --------------------------------------------------------------------------


def test_the_output_multiple_comes_from_config() -> None:
    """`output bills at Nx input` has to be the configured ratio, whatever it is."""
    expected = config.COST.output_per_1k / config.COST.input_per_1k
    detail = aws_run._cost_detail("refund", ev.CURRENT, _usage(243, 12))
    check(f"{expected:.0f}x input" in detail,
          f"the row states the configured {expected:.0f}x ({detail[:60]!r})")
    src = pathlib.Path(aws_run.__file__).read_text()
    body = src.split("def _cost_detail(", 1)[1].split("\ndef ", 1)[0]
    code = "\n".join(line for line in body.split("\n")
                     if not line.lstrip().startswith("#"))
    check("5x" not in code and "5 x" not in code,
          "and the multiple is not written into the sentence as a literal")


# --------------------------------------------------------------------------
# 3 -- the refund row names what actually drives it
# --------------------------------------------------------------------------


def test_a_multi_turn_refund_row_names_the_mechanism_not_a_defence() -> None:
    """The refund row states what it charged for and that both phases charged the same way.

    This sentence went through two wrong versions. It blamed the higher answer cap, which
    was written while `converse_tool` reported only the final turn's usage. Then it said
    "the loop costs this, not the governed data", which was a defence rather than a
    measurement: the loop only ran on the governed side, so the two could not be
    separated. Pointing the fragmented pass at the same loop over its own cache separated
    them, and the row can now say the plain thing.
    """
    detail = aws_run._cost_detail("refund", ev.GOVERNED, _usage(698, 158, turns=2))
    check("2 billed Converse turns per decision" in detail,
          f"the row says how many calls it priced ({detail[-120:]!r})")
    check("resends the first turn's prompt" in detail,
          "and the mechanism that makes the input that big")
    check("differ by data version only" in detail,
          "and that the two figures are comparable, which is the point of the change")
    for defence in ("not the governed data", "higher answer cap"):
        check(defence not in detail,
              f"without arguing attribution ({defence!r} is gone)")


def test_a_difference_that_rounds_to_zero_claims_no_direction() -> None:
    """"regressed -0%" is not a finding, and it sat on the closing board.

    Once both refund phases ran the same tool-use loop, the two cost figures measured the
    same mechanism and differed by run-to-run token variance: $6.16 against $6.19. A whole
    percent of that is zero, so the board printed "regressed -0%", coloured the row red,
    and attached the explanation line meant for genuine regressions. The sign was noise.

    A direction is only claimed when the printed figure can show it. Equality still reads
    "no change", as it always did; this widens that to differences the precision hides.
    """
    from reinvent_demo.evidence import Metric, _delta_note

    def note(cur, gov, unit="$", lower=True):
        def mk(phase, value):
            return Metric(key="k", label="K", phase=phase, value=value, unit=unit,
                          lower_is_better=lower)
        return _delta_note(mk("current", cur), mk("governed", gov))

    check(note(6.16, 6.19) == "no change",
          f"three cents apart is no change, not a regression ({note(6.16, 6.19)!r})")
    check(note(4.78, 4.76) == "no change",
          f"and two cents the other way is not an improvement ({note(4.78, 4.76)!r})")
    # Every genuine move keeps its direction, including the regression this demo earned.
    for cur, gov, expected in ((6.77, 4.20, "improved +38%"),
                               (6.35, 0.15, "improved +98%"),
                               (14.23, 9.22, "improved +35%"),
                               (0.91, 3.21, "regressed -253%")):
        check(note(cur, gov) == expected,
              f"{cur} -> {gov} still reads {expected!r} (got {note(cur, gov)!r})")
    check(note(100.0, 100.0, "%", False) == "no change", "equal percentages unchanged")
    check(note(84.3, 99.4, "%", False) == "improved",
          "and a percentage row keeps its direction, having no percent to round")


def test_the_triage_row_admits_it_mixes_two_variables() -> None:
    """triage changes serving path AND data between phases, so its row must say so.

    The fragmented pass serves triage from Converse and the governed pass from a hosted
    endpoint, because there is no v1 endpoint to compare against. Refund was fixed by
    running the same loop on both sides; triage cannot be, so it is labelled instead of
    quietly presented as a like-for-like comparison.
    """
    detail = aws_run._cost_detail("triage", ev.GOVERNED, _usage(500, 40))
    check("mixes the serving path" in detail,
          f"the triage row states the confound ({detail[-90:]!r})")
    check("500 in + 40 out" in detail, "while still carrying its measured profile")


def test_a_single_turn_refund_row_does_not_claim_a_loop() -> None:
    """The current-state refund path makes one call, so it must not blame a loop."""
    detail = aws_run._cost_detail("refund", ev.CURRENT, _usage(243, 12, turns=1))
    check("billed Converse turns per decision" not in detail,
          f"no turn count is claimed for a single call ({detail!r})")
    check("not the governed data" not in detail,
          "and no driver is named where there is nothing to explain")


def test_governed_chat_keeps_its_own_caveat() -> None:
    """chat governed makes no model call, so a token profile would be the wrong story."""
    detail = aws_run._cost_detail("chat", ev.GOVERNED, costs.Usage())
    check("no model inference" in detail, "the retrieve-only caveat survives")
    check("retrieval charge" in detail,
          "including the charge this token model does not cover")
    check("0 in + 0 out" not in detail,
          "and a zero profile is not printed as if it were the measurement")


# --------------------------------------------------------------------------
# 4 -- turns survive accumulation and averaging
# --------------------------------------------------------------------------


def test_turns_survive_summing_and_averaging() -> None:
    """26 decisions of two billed calls each must average back to two, not three.

    `Usage` defaults to one billed call, which is right for a measurement and off by one
    for a running total, so the accumulator is seeded at zero. Pinned here because the
    seed is easy to lose in a refactor and the symptom is a plausible-looking number.
    """
    acc = costs.Usage(turns=0)
    for _ in range(26):
        acc.add(_usage(698, 158, turns=2))
    check(acc.turns == 52, f"the sum is every billed call (got {acc.turns})")
    per = costs.representative_usage(acc, 26)
    check(per.turns == 2, f"and averages back to two per decision (got {per.turns})")
    check(per.total_input() == 698 and per.output_tokens == 158,
          "with the token profile intact")
    src = pathlib.Path(aws_run.__file__).read_text()
    check("costs.Usage(turns=0)" in src,
          "run_pass seeds its accumulators at zero billed calls")


def test_a_priced_decision_never_reports_zero_turns() -> None:
    """A row that was priced was priced from at least one call."""
    per = costs.representative_usage(costs.Usage(turns=0, context_tokens=10), 5)
    check(per.turns == 1, f"the floor is one, not zero (got {per.turns})")
    detail = aws_run._cost_detail("refund", ev.GOVERNED, per)
    check("0 Converse turns" not in detail, "so no row claims it charged for nothing")


def main() -> int:
    print("test_cost_detail: every projected cost row shows its tokens")
    try:
        test_every_priced_row_states_its_tokens()
        test_the_profile_follows_the_measurement()
        test_large_counts_are_readable_on_a_projector()
        test_the_output_multiple_comes_from_config()
        test_a_multi_turn_refund_row_names_the_mechanism_not_a_defence()
        test_a_difference_that_rounds_to_zero_claims_no_direction()
        test_the_triage_row_admits_it_mixes_two_variables()
        test_a_single_turn_refund_row_does_not_claim_a_loop()
        test_governed_chat_keeps_its_own_caveat()
        test_turns_survive_summing_and_averaging()
        test_a_priced_decision_never_reports_zero_turns()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all cost-detail checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
