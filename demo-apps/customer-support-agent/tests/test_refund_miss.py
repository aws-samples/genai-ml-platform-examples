#!/usr/bin/env python3
"""Property test: an unreadable refund answer is a Miss, never gold-derived.

Credential-free and dependency-free, matching local_checks.py / test_converse_tool.py.
Run with:

    ./.venv/bin/python -m tests.test_refund_miss

Property 3: An unreadable answer is a Miss, never gold-derived.
This is the demo's core honesty property for the refund tool-use path. bedrock.converse_tool
is patched with a fake that returns UNREADABLE final text (empty, chatty with no verdict,
malformed JSON) across many generated inputs. Asserts, for every input:
  * refund_approved is None (a Miss),
  * answer_how == bedrock.HOW_UNDETERMINED,
  * refund_approved != the gold value -- so an unreadable answer can never be scored as a
    correct (or wrongly approved) refund. Because refund_approved is None, this holds for
    gold True and gold False alike.

No boto3 and no credentials: converse_tool is replaced so no runtime is touched.

Validates: Requirements 3.5, 7.1, 7.3
"""

from __future__ import annotations

import os
import random
import sys

os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import apps, bedrock, config, consumers  # noqa: E402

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


# Final texts a model might return that carry NO readable refund_approved verdict.
UNREADABLE = [
    "",                                   # empty final turn
    "   \n  ",                            # whitespace only
    "Let me think about this some more.", # chatty, no verdict
    "I looked up the product for you.",   # chatty, no verdict
    '{"refund_approved":',                # malformed JSON, truncated
    '{"foo": "bar"}',                     # well-formed JSON, wrong key
    "the customer seems frustrated",      # prose with no verdict word
]


def _patch_converse_tool(final_text: str):
    """Patch bedrock.converse_tool to return `final_text` and a benign ConverseResult.

    Returns the original for restore. The fake never calls tool_impl or a runtime, so no
    boto3/credentials are needed; it just supplies the unreadable final turn.
    """
    original = bedrock.converse_tool
    result = bedrock.ConverseResult(text=final_text, input_tokens=42, output_tokens=7)

    def fake(system_text, user_text, tool_config, tool_impl, *, model_id=None,
             max_tokens=300, max_turns=3):
        return final_text, result

    bedrock.converse_tool = fake  # type: ignore[assignment]
    return original


def _ticket(rng: random.Random) -> dict:
    return {
        "ticket_id": f"T-{rng.randint(100000, 199999)}",
        "product_id": f"P-{rng.randint(10000, 99999)}",
        "transcript": "please refund this, it did not work out",
    }


def test_unreadable_final_text_is_a_miss() -> None:
    """Across generated tickets x unreadable texts x both gold values: None + UNDETERMINED,
    and refund_approved never equals the gold value."""
    rng = random.Random(20261203)
    all_none = True
    all_undetermined = True
    never_gold = True
    contract_ok = True

    for _ in range(160):
        ticket = _ticket(rng)
        # The snapshot is irrelevant to the Miss path (converse_tool is faked), but it
        # carries a version tag because the decision now REPORTS that tag rather than
        # asserting "v2". Half the cases leave it off, so the "?" path is exercised too.
        expect_version = rng.choice(["v1", "v2", None])
        snapshot = {"product_id": ticket["product_id"],
                    "return_class": rng.choice(config.RETURN_CLASSES)}
        if expect_version:
            snapshot["_version"] = expect_version
        products_v2 = {ticket["product_id"]: snapshot}
        final_text = rng.choice(UNREADABLE)
        original = _patch_converse_tool(final_text)
        try:
            decision, usage = apps.refund_decide_tooluse(
                ticket, products_v2, "return policy text")
        finally:
            bedrock.converse_tool = original  # type: ignore[assignment]

        if decision["refund_approved"] is not None:
            all_none = False
        if decision["answer_how"] != bedrock.HOW_UNDETERMINED:
            all_undetermined = False
        # Never gold-derived: check against BOTH possible gold values.
        for gold in (True, False):
            if decision["refund_approved"] == gold:
                never_gold = False
        # Contract keys match bedrock.refund_decide exactly, and the reported snapshot
        # version is the one the snapshot carried. It was the literal "v2", which meant
        # this path could only ever claim governed data and the fragmented pass had to
        # use a different code path -- putting the serving mechanism into a column meant
        # to vary by data version alone. An untagged snapshot reports "?", same as the
        # Converse path, rather than guessing.
        if (set(decision) != {"ticket_id", "product_id", "refund_approved", "answer_how",
                              "reason", "return_class", "tool_snapshot_version"}
                or decision["tool_snapshot_version"] != (expect_version or "?")
                or decision["ticket_id"] != ticket["ticket_id"]
                or decision["product_id"] != ticket["product_id"]
                or not isinstance(usage, consumers.Usage)):
            contract_ok = False

    check(all_none, "unreadable final text -> refund_approved is None (a Miss)")
    check(all_undetermined, "unreadable final text -> answer_how is HOW_UNDETERMINED")
    check(never_gold, "refund_approved never equals the gold value (never gold-derived)")
    check(contract_ok, "decision keys match refund_decide exactly; the snapshot version\n          is read from the snapshot, and is \"?\" when it carries none")


def test_unknown_product_is_a_miss() -> None:
    """When the tool cannot find the product, the model gets no class to state; a final
    turn with no verdict is a Miss. Modeled here by an unreadable final text, since the
    tool returning an error means Nova has no class to affirm."""
    rng = random.Random(99)
    all_none = True
    for _ in range(40):
        ticket = _ticket(rng)
        products_v2: dict[str, dict] = {}  # product genuinely absent -> tool errors
        original = _patch_converse_tool("I could not find that product.")
        try:
            decision, _ = apps.refund_decide_tooluse(ticket, products_v2, "policy")
        finally:
            bedrock.converse_tool = original  # type: ignore[assignment]
        if decision["refund_approved"] is not None or decision["answer_how"] != bedrock.HOW_UNDETERMINED:
            all_none = False
    check(all_none, "unknown product + no verdict -> None with HOW_UNDETERMINED")


def main() -> int:
    print("test_refund_miss: unreadable refund answer is a Miss, never gold-derived")
    test_unreadable_final_text_is_a_miss()
    test_unknown_product_is_a_miss()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all refund miss checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
