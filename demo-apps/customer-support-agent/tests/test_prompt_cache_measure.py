"""Test: prompt-cache measurement reports WHY, and never publishes an unmeasured 0%.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_prompt_cache_measure

Notebook 06 measured prompt caching on a ~265-token prefix against Nova Lite, whose
minimum is 1,024 tokens per cache checkpoint. Per the Bedrock docs, a checkpoint below the
minimum still succeeds and still reports a cache WRITE, but the prefix is never cached, so
cacheRead stays 0 forever. The notebook recorded that as

    Prompt cache hit ratio [governed] 0.0%  (0 cached tokens/call, measured)

which reads as "caching does not work" when the truth is "this prefix was never eligible".
Publishing it is the same error as grading an unreadable model answer against ground
truth: a number whose real meaning is "not measured".

So: check the threshold BEFORE calling, make no AWS call when ineligible, and distinguish
an ineligible prefix from an eligible one that missed (the docs allow that: a cache entry
is held by the server that wrote it, on a 5-minute TTL).

Validates: Requirements 4.2, 7.1
"""

from __future__ import annotations

import os
import sys

os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import bedrock, config, consumers  # noqa: E402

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


class _FakeResult:
    def __init__(self, read=0, write=0, inp=100, out=20):
        self.cache_read_tokens = read
        self.cache_write_tokens = write
        self.input_tokens = inp
        self.output_tokens = out
        self.text = "{}"


def test_model_minimums() -> None:
    """The per-model minimums come from the documented limits table."""
    check(config.cache_min_prefix_tokens("us.amazon.nova-lite-v1:0") == 1024,
          "Nova Lite minimum is 1024, and the us. inference-profile prefix still matches")
    check(config.cache_min_prefix_tokens("amazon.nova-micro-v1:0") == 1024,
          "the bare Nova model id matches the same entry")
    check(config.cache_min_prefix_tokens("anthropic.claude-sonnet-5-5") == 512,
          "the Claude line minimum is 512")
    check(config.cache_min_prefix_tokens("some.unknown-model") ==
          config.CACHE_MIN_PREFIX_TOKENS_DEFAULT,
          "an unknown model falls back to the larger default (reported ineligible, not "
          "silently assumed cacheable)")


def test_short_prefix_makes_no_call_and_reports_why() -> None:
    """Below the minimum: no AWS call, no ratio, and a reason naming both numbers."""
    calls: list[int] = []
    real = bedrock.converse
    bedrock.converse = lambda *a, **k: calls.append(1)  # type: ignore[assignment]
    try:
        res = bedrock.measure_prefix_cache("tiny prefix", "probe")
    finally:
        bedrock.converse = real  # type: ignore[assignment]

    check(calls == [], "NO Bedrock call is made for an ineligible prefix")
    check(res["eligible"] is False, "eligible is False")
    check(res["hit_ratio"] == 0.0 and res["cached_tokens"] == 0,
          "no ratio and no cached tokens are produced")
    check(str(res["min_tokens"]) in res["reason"],
          "the reason names the model's minimum")
    check("not measured" in res["reason"].lower(),
          "the reason says it was NOT MEASURED, rather than implying a measured zero")
    check(res["warm"] is None, "there is no warm result to misread")


def test_eligible_prefix_reports_the_hit() -> None:
    """Above the minimum with a warm read: ratio computed from the warm call."""
    long_prefix = "x" * (config.cache_min_prefix_tokens() * 4 + 400)
    seq = [_FakeResult(read=0, write=900), _FakeResult(read=900, write=0, inp=100)]
    calls: list[int] = []
    real = bedrock.converse
    bedrock.converse = lambda *a, **k: (calls.append(1), seq[min(len(calls) - 1,
                                                                 len(seq) - 1)])[1]  # type: ignore[assignment]
    try:
        res = bedrock.measure_prefix_cache(long_prefix, "probe", pause_s=0)
    finally:
        bedrock.converse = real  # type: ignore[assignment]

    check(res["eligible"] is True, "a long prefix is eligible")
    check(len(calls) == 2, f"exactly two calls for a warm hit, no retry needed (got {len(calls)})")
    check(res["cached_tokens"] == 900, "cached tokens come from the warm call")
    check(abs(res["hit_ratio"] - 900 / 1000) < 1e-9,
          f"hit ratio is cached/(cached+input) (got {res['hit_ratio']})")
    check("served from cache" in res["reason"], "the reason reports the hit")


def test_eligible_but_missing_retries_then_explains() -> None:
    """Eligible with a persistent miss: retried, then explained as TTL/server affinity."""
    long_prefix = "x" * (config.cache_min_prefix_tokens() * 4 + 400)
    calls: list[int] = []
    real = bedrock.converse
    bedrock.converse = lambda *a, **k: (calls.append(1),
                                        _FakeResult(read=0, write=900))[1]  # type: ignore[assignment]
    try:
        res = bedrock.measure_prefix_cache(long_prefix, "probe", warm_attempts=2, pause_s=0)
    finally:
        bedrock.converse = real  # type: ignore[assignment]

    check(len(calls) == 3, f"cold + two warm attempts before giving up (got {len(calls)})")
    check(res["eligible"] is True and res["cached_tokens"] == 0,
          "eligible, but nothing was read")
    check("TTL" in res["reason"] or "server" in res["reason"],
          "the reason explains server affinity / TTL rather than blaming the prefix")
    check("below" not in res["reason"],
          "an eligible miss is NOT reported as a too-short prefix")


def test_notebook_prefix_is_cacheable_and_within_the_cap() -> None:
    """Notebook 06's prefix clears the minimum and stays under Nova's 20K cache cap."""
    from reinvent_demo import source

    v2 = source.generate(config.DATA_VERSION_AFTER)
    prefix = (bedrock.TRIAGE_SYSTEM
              + "\n\nPOLICY INDEX (stable, governed)\n" + source.policy_index(v2)
              + "\n\nPOLICIES (full governed text)\n"
              + "\n\n".join(source._policy_text(p) for p in v2.policies))
    approx = consumers.est_tokens(prefix)
    minimum = config.cache_min_prefix_tokens("us.amazon.nova-lite-v1:0")
    check(approx >= minimum,
          f"the notebook prefix (~{approx} tok) clears the {minimum}-token minimum")
    check(approx < 20000,
          f"and stays under the 20K Nova prompt-cache cap (~{approx} tok)")

    import pathlib
    nb = pathlib.Path("nbsrc/06_aws_cost_levers_live.py").read_text()
    check("measure_prefix_cache" in nb,
          "notebook 06 measures through bedrock.measure_prefix_cache (logic not in the cell)")
    check("POLICIES (full governed text)" in nb,
          "notebook 06 puts the full governed policy text in the stable prefix")
    check('if cache["cached_tokens"]:' in nb,
          "notebook 06 records the metric ONLY when a cache read actually happened")


def main() -> int:
    print("test_prompt_cache_measure: eligibility, reasons, and no unmeasured 0%")
    test_model_minimums()
    test_short_prefix_makes_no_call_and_reports_why()
    test_eligible_prefix_reports_the_hit()
    test_eligible_but_missing_retries_then_explains()
    test_notebook_prefix_is_cacheable_and_within_the_cap()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all prompt-cache measurement checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
