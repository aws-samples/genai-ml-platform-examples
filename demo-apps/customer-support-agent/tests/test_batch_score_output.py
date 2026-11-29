"""Test: batch.score_output grades a completed job and reports how answers were read.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_batch_score_output

score_output read `_grade_queue` as a bare bool, but it returns `(hit, how)`. So scoring a
completed job raised

    TypeError: unsupported operand type(s) for +=: 'int' and 'tuple'

AFTER the Bedrock batch job had been submitted and billed. Only reachable with
DEMO_RUN_BATCH=1, which is why it survived: the guard defaults off, so nothing ever scored
real output.

Fixing the unpack also made the provenance available, and this path needs it for the same
reason run_pass does: an answer that cannot be read is a MISS, never a gold-derived value,
so a low accuracy with a low read rate is a parsing problem rather than a worse model.
Those two have to stay distinguishable.

Validates: Requirements 2.5, 4.3, 7.1
"""

from __future__ import annotations

import json
import os
import sys
import types

os.environ.setdefault("DEMO_MODE", "aws")
os.environ.setdefault("DEMO_BUCKET", "test-bucket")

from reinvent_demo import batch, config, source  # noqa: E402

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


def _nova(text: str) -> dict:
    return {"output": {"message": {"content": [{"text": text}]}}}


class _FakeS3:
    def __init__(self, lines: list[str]):
        self._body = "\n".join(lines).encode()

    def list_objects_v2(self, **kwargs):
        return {"Contents": [{"Key": "pre/job/triage.jsonl.out"}]}

    def get_object(self, **kwargs):
        return {"Body": types.SimpleNamespace(read=lambda: self._body)}


def _score(lines: list[str]):
    saved = config.aws_client
    config.aws_client = lambda service: _FakeS3(lines)  # type: ignore[assignment]
    try:
        return batch.score_output("s3://test-bucket/pre/job/", _V2)
    finally:
        config.aws_client = saved  # type: ignore[assignment]


_V2 = source.generate(config.DATA_VERSION_AFTER)


def _line(rid: str, text: str) -> str:
    return json.dumps({"recordId": rid, "modelOutput": _nova(text)})


def _strict(rid: str) -> str:
    g = _V2.gold[rid]
    return _line(rid, json.dumps({"queue": g["queue"], "priority": g["priority"],
                                  "policy_citation": g["policy_citation"]}))


def _lenient(rid: str) -> str:
    """Right queue, malformed citation: parse_strict rejects it, the regex recovers it."""
    g = _V2.gold[rid]
    return _line(rid, '{"queue": "%s", "priority": "p2", "policy_citation": "bad"}'
                 % g["queue"])


def _unreadable(rid: str) -> str:
    return _line(rid, "I think this belongs with the returns team.")


def test_scoring_a_completed_job_does_not_raise() -> None:
    """The regression itself: scoring real output used to TypeError."""
    rids = list(_V2.gold)[:3]
    try:
        res = _score([_strict(r) for r in rids])
        raised = None
    except TypeError as exc:
        res, raised = None, exc
    check(raised is None, f"score_output does not raise on a completed job ({raised})")
    check(res is not None and res["records"] == 3, "all three records were graded")
    check(res is not None and res["queue_accuracy"] == 1.0,
          "three strict, correct answers score 100%")


def test_unreadable_answers_are_misses_not_credits() -> None:
    """An answer that cannot be read must count against accuracy, never for it."""
    rids = list(_V2.gold)[:4]
    res = _score([_strict(rids[0]), _strict(rids[1]),
                  _unreadable(rids[2]), _unreadable(rids[3])])
    check(res["records"] == 4, "unreadable answers are still counted as records")
    check(res["queue_accuracy"] == 0.5,
          f"two of four readable and correct -> 50% (got {res['queue_accuracy']})")
    check(res["provenance"]["unparsed"] == 2, "both unreadable answers are reported")
    check(res["read_from_model"] == 0.5,
          f"the read rate reports the half that was readable (got {res['read_from_model']})")


def test_provenance_separates_strict_from_lenient() -> None:
    """strict / lenient / unparsed are counted separately, so leniency stays visible."""
    rids = list(_V2.gold)[:6]
    res = _score([_strict(rids[0]), _strict(rids[1]),
                  _lenient(rids[2]), _lenient(rids[3]),
                  _unreadable(rids[4]), _unreadable(rids[5])])
    prov = res["provenance"]
    check(prov["strict"] == 2, f"two strict parses (got {prov['strict']})")
    check(prov["lenient"] == 2, f"two regex-recovered parses (got {prov['lenient']})")
    check(prov["unparsed"] == 2, f"two unreadable (got {prov['unparsed']})")
    check(sum(prov.values()) == res["records"],
          "every graded record is accounted for in exactly one bucket")
    check(res["queue_accuracy"] > res["read_from_model"] - 0.0001
          and abs(res["read_from_model"] - 4 / 6) < 1e-4,
          "a lenient hit still counts as read from the model")


def test_every_configured_queue_is_recoverable_leniently() -> None:
    """The lenient regex must handle EVERY name in config.QUEUES, digits included.

    It was `[a-z_]+`, so `billing_tier2` and `tech_support_tier1` could not be recovered:
    a right-queue answer with a malformed citation was graded unparsed (a miss) rather
    than lenient (a hit), under-reporting triage accuracy for two of five queues.
    """
    from reinvent_demo import aws_run

    for queue in config.QUEUES:
        text = ('{"queue": "%s", "priority": "p2", "policy_citation": "malformed"}'
                % queue)
        hit, how = aws_run._grade_queue(text, queue)
        check(how == "lenient" and hit,
              f"{queue} is recovered by the lenient path (got how={how}, hit={hit})")
    hit, how = aws_run._grade_queue("route it to the returns team please", "shipping_claims")
    check(how == "unparsed" and not hit,
          "prose with no JSON is still unparsed and still a miss")


def test_usage_is_aggregated_and_converts_to_a_per_call_profile() -> None:
    """Bedrock reports per-record tokens; they become the triage cost profile.

    Without this the cost projection had to assume a prompt, and the assumption used was
    the prompt-cache lever's stable prefix -- a different, ~8x larger prompt than the
    batch manifest sends.
    """
    rids = list(_V2.gold)[:2]
    lines = []
    for rid, (ti, to) in zip(rids, [(400, 40), (500, 50)]):
        g = _V2.gold[rid]
        rec = {"recordId": rid,
               "modelOutput": {**_nova(json.dumps(
                   {"queue": g["queue"], "priority": g["priority"],
                    "policy_citation": g["policy_citation"]})),
                   "usage": {"inputTokens": ti, "outputTokens": to,
                             "totalTokens": ti + to}}}
        lines.append(json.dumps(rec))
    res = _score(lines)

    u = res["usage"]
    check(u["records_with_usage"] == 2, "both records' usage is counted")
    check(u["mean_input_tokens"] == 450.0, f"mean input is the mean (got {u['mean_input_tokens']})")
    check(u["mean_output_tokens"] == 45.0, f"mean output is the mean (got {u['mean_output_tokens']})")
    check(u["total_input_tokens"] == 900, "totals are summed")

    prof = batch.measured_usage(res)
    check(prof is not None, "a per-call profile is derived from the measured usage")
    check(prof.total_input() == 450 and prof.output_tokens == 45,
          f"the profile carries the measured means (got {prof})")
    check(prof.system_tokens == 0,
          "nothing is attributed to system_tokens: a batch prompt has no cache point, so "
          "it must not look cacheable to the cache lever")


def test_measured_usage_is_none_when_the_job_reported_none() -> None:
    """No usage in the output -> None, so the caller falls back and can say it did."""
    rid = list(_V2.gold)[0]
    res = _score([_strict(rid)])   # _strict() writes no usage block
    check(res["usage"]["records_with_usage"] == 0, "no usage records counted")
    check(batch.measured_usage(res) is None, "measured_usage returns None, not a zero profile")
    check(batch.measured_usage({}) is None, "and tolerates a missing usage key entirely")


def test_records_without_gold_are_skipped_not_graded() -> None:
    """An output row the demo has no ground truth for is ignored, not scored."""
    rid = list(_V2.gold)[0]
    res = _score([_strict(rid), _line("NOT-A-REAL-TICKET", '{"queue": "returns"}')])
    check(res["records"] == 1, "only the record with gold is graded")
    check(sum(res["provenance"].values()) == 1,
          "and only that one appears in the provenance counts")


def main() -> int:
    print("test_batch_score_output: grading a completed batch job, with provenance")
    test_scoring_a_completed_job_does_not_raise()
    test_unreadable_answers_are_misses_not_credits()
    test_provenance_separates_strict_from_lenient()
    test_every_configured_queue_is_recoverable_leniently()
    test_usage_is_aggregated_and_converts_to_a_per_call_profile()
    test_measured_usage_is_none_when_the_job_reported_none()
    test_records_without_gold_are_skipped_not_graded()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all batch scoring checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
