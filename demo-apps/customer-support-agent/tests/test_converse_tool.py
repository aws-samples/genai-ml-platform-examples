#!/usr/bin/env python3
"""Property-style test for the bedrock.converse_tool tool-use loop.

Credential-free and dependency-free, matching local_checks.py / test_config_apps.py.
Run with:

    ./.venv/bin/python -m tests.test_converse_tool

The runtime Converse client is replaced with a fake that emits a tool_use turn and then a
final text turn, so no boto3 and no credentials are needed. bedrock._runtime is patched --
the same accessor converse() and converse_tool() use to obtain the client.

Property 4: Provenance vocabulary is preserved across backends.
Asserts, across many generated tool inputs:
  * tool_impl is invoked with the exact input the model requested (the toolUse block).
  * the model's final text is returned as final_text, and last_result carries usage.
  * a runtime that always asks for a tool stops at max_turns without looping forever.

Validates: Requirements 3.6, 7.2
"""

from __future__ import annotations

import os
import random
import sys

os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import bedrock  # noqa: E402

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


TOOL_CONFIG = {
    "tools": [{
        "toolSpec": {
            "name": "product_lookup",
            "description": "Look up a product.",
            "inputSchema": {"json": {
                "type": "object",
                "properties": {"product_id": {"type": "string"}},
                "required": ["product_id"],
            }},
        }
    }]
}


class FakeRuntimeToolThenText:
    """First converse() call returns a tool_use turn requesting `requested_input`; the
    second returns a final text turn. Records the messages sent on each call so the test
    can confirm the toolResult reply was appended after the assistant tool_use turn."""

    def __init__(self, requested_input: dict, final_text: str, tool_use_id: str):
        self.requested_input = requested_input
        self.final_text = final_text
        self.tool_use_id = tool_use_id
        self.calls: list[dict] = []

    def converse(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.calls) == 1:
            return {
                "stopReason": "tool_use",
                "output": {"message": {"role": "assistant", "content": [
                    {"toolUse": {"toolUseId": self.tool_use_id,
                                 "name": "product_lookup",
                                 "input": self.requested_input}},
                ]}},
                "usage": {"inputTokens": 40, "outputTokens": 12},
            }
        return {
            "stopReason": "end_turn",
            "output": {"message": {"role": "assistant", "content": [
                {"text": self.final_text},
            ]}},
            "usage": {"inputTokens": 55, "outputTokens": 20},
        }


class FakeRuntimeAlwaysTool:
    """Always returns a tool_use turn -- exercises the max_turns guard."""

    def __init__(self):
        self.call_count = 0

    def converse(self, **kwargs):
        self.call_count += 1
        return {
            "stopReason": "tool_use",
            "output": {"message": {"role": "assistant", "content": [
                {"toolUse": {"toolUseId": f"t{self.call_count}",
                             "name": "product_lookup",
                             "input": {"product_id": "p"}}},
            ]}},
            "usage": {"inputTokens": 10, "outputTokens": 3},
        }


def _patch_runtime(fake):
    """Patch bedrock._runtime to return `fake`; return the original for restore."""
    original = bedrock._runtime
    bedrock._runtime = lambda: fake  # type: ignore[assignment]
    return original


def test_tool_invoked_and_final_text_returned() -> None:
    """Over many generated inputs: tool_impl sees the requested input, final text returns,
    the loop makes exactly two runtime calls, and the toolResult reply is well-formed."""
    rng = random.Random(20261203)
    all_inputs_ok = True
    all_text_ok = True
    all_calls_ok = True
    all_reply_ok = True

    for i in range(120):
        requested = {"product_id": f"P-{rng.randint(0, 9999):04d}"}
        final_text = rng.choice([
            'Approved. {"refund_approved": true}',
            'Denied. {"refund_approved": false}',
            "",  # a final turn may carry no text
            "one line verdict only",
        ])
        use_id = f"tool-{i}"
        fake = FakeRuntimeToolThenText(requested, final_text, use_id)
        original = _patch_runtime(fake)

        seen: list[tuple[str, dict]] = []

        def tool_impl(name, tool_input):
            seen.append((name, tool_input))
            return {"product_id": tool_input.get("product_id"), "return_class": "standard_30d"}

        try:
            text, result = bedrock.converse_tool(
                "system", "user question", TOOL_CONFIG, tool_impl, max_turns=3)
        finally:
            bedrock._runtime = original  # type: ignore[assignment]

        # tool_impl invoked exactly once with the requested name + input.
        if seen != [("product_lookup", requested)]:
            all_inputs_ok = False
        # Final text is the model's final turn. Usage is the SUM over both turns: this
        # fake bills 40+12 on the tool_use turn and 55+20 on the final one, and Bedrock
        # charges for both. This asserted the final turn's 55/20 alone, which is how the
        # under-count survived; the sum is what the cost model has to price.
        if text != final_text or result.text != final_text:
            all_text_ok = False
        if result.input_tokens != 40 + 55 or result.output_tokens != 12 + 20:
            all_text_ok = False
        if result.turns != 2:
            all_text_ok = False
        # Exactly two runtime calls: the initial turn and the post-tool follow-up.
        if len(fake.calls) != 2:
            all_calls_ok = False
        # The follow-up call's messages: [user, assistant tool_use, user toolResult].
        follow_msgs = fake.calls[1]["messages"]
        ok_reply = (
            len(follow_msgs) == 3
            and follow_msgs[1]["role"] == "assistant"
            and "toolUse" in follow_msgs[1]["content"][0]
            and follow_msgs[2]["role"] == "user"
            and follow_msgs[2]["content"][0]["toolResult"]["toolUseId"] == use_id
            and "json" in follow_msgs[2]["content"][0]["toolResult"]["content"][0]
        )
        # toolConfig was passed on every call.
        ok_reply = ok_reply and all(c.get("toolConfig") is TOOL_CONFIG for c in fake.calls)
        if not ok_reply:
            all_reply_ok = False

    check(all_inputs_ok, "tool_impl invoked once with the requested name and input")
    check(all_text_ok, "final text returned, and usage summed over both billed turns")
    check(all_calls_ok, "loop makes exactly two runtime calls for one tool round-trip")
    check(all_reply_ok,
          "assistant tool_use turn appended before the user toolResult reply; "
          "toolConfig passed each call")


def test_max_turns_guard_stops_the_loop() -> None:
    """A runtime that always asks for a tool must stop at max_turns, not loop forever."""
    for max_turns in (1, 2, 3, 5):
        fake = FakeRuntimeAlwaysTool()
        original = _patch_runtime(fake)
        calls = {"n": 0}

        def tool_impl(name, tool_input):
            calls["n"] += 1
            return {"ok": True}

        try:
            text, result = bedrock.converse_tool(
                "system", "user", TOOL_CONFIG, tool_impl, max_turns=max_turns)
        finally:
            bedrock._runtime = original  # type: ignore[assignment]

        # Initial call + one follow-up per tool turn == max_turns + 1 runtime calls.
        check(fake.call_count == max_turns + 1,
              f"max_turns={max_turns}: stops after {max_turns + 1} runtime calls")
        check(calls["n"] == max_turns,
              f"max_turns={max_turns}: tool invoked exactly {max_turns} times")
        # No final text was ever produced; final_text is the empty string, not an error.
        check(text == "", f"max_turns={max_turns}: returns empty final text, no exception")


def test_usage_is_summed_over_every_billed_turn() -> None:
    """Bedrock bills each Converse call. This loop makes at least two, so both count.

    `result` was overwritten on each turn, so the usage returned was the final turn's
    alone. That made the one path in this demo that uses tool use look cheaper than it
    is, and the refund cost row on the closing board read the under-stated number. The
    error ran in the direction that flatters the demo, which is the direction this repo
    cannot afford to be wrong in.

    Text still comes from the last turn: it is the only turn that carries an answer.
    """
    class TwoTurn:
        def __init__(self):
            self.n = 0

        def converse(self, **kwargs):
            self.n += 1
            if self.n == 1:
                return {"stopReason": "tool_use",
                        "usage": {"inputTokens": 316, "outputTokens": 20},
                        "output": {"message": {"role": "assistant", "content": [
                            {"toolUse": {"toolUseId": "t1", "name": "product_lookup",
                                         "input": {"product_id": "P-1"}}}]}}}
            return {"stopReason": "end_turn",
                    "usage": {"inputTokens": 382, "outputTokens": 138},
                    "output": {"message": {"content": [{"text": "final answer"}]}}}

    fake = TwoTurn()
    original = _patch_runtime(fake)
    try:
        text, result = bedrock.converse_tool(
            "system", "user", TOOL_CONFIG, lambda n, i: {"return_class": "x"})
    finally:
        bedrock._runtime = original  # type: ignore[assignment]

    check(fake.n == 2, f"the loop made two billed calls (got {fake.n})")
    check(result.input_tokens == 316 + 382,
          f"input is summed over both turns (got {result.input_tokens}, "
          f"not the final turn's 382)")
    check(result.output_tokens == 20 + 138,
          f"and so is output (got {result.output_tokens}, not 138)")
    check(result.turns == 2, f"with the billed turn count recorded (got {result.turns})")
    check(text == "final answer", "the text is still the last turn's")
    usage = bedrock._usage_from(result, 60)
    check(usage.total_input() == 698,
          f"the cost model sees every billed input token (got {usage.total_input()})")
    check(usage.turns == 2, "and knows how many calls it is pricing")


def test_a_single_call_still_reports_one_turn() -> None:
    """Nothing about a plain call changes, which is most of the demo's token counts."""
    class OneCall:
        def converse(self, **kwargs):
            return {"stopReason": "end_turn",
                    "usage": {"inputTokens": 120, "outputTokens": 18},
                    "output": {"message": {"content": [{"text": "done"}]}}}

    original = _patch_runtime(OneCall())
    try:
        res = bedrock.converse("system", "user")
    finally:
        bedrock._runtime = original  # type: ignore[assignment]
    check(res.turns == 1, f"converse reports one turn (got {res.turns})")
    check(bedrock._usage_from(res, 10).turns == 1, "and carries it into Usage")


def main() -> int:
    print("test_converse_tool: bedrock.converse_tool tool-use loop")
    test_tool_invoked_and_final_text_returned()
    test_max_turns_guard_stops_the_loop()
    test_usage_is_summed_over_every_billed_turn()
    test_a_single_call_still_reports_one_turn()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all converse_tool checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
