#!/usr/bin/env python3
"""Smoke test: an unavailable refund tool-use loop falls back and still answers.

Credential-free and dependency-free, matching local_checks.py / test_converse_tool.py.
Run with:

    ./.venv/bin/python -m tests.test_refund_fallback

Property 7: Unavailable backend falls back and still answers.

Fallback boundary (design "Error handling and fallbacks"): the fallback WIRING lives in
the caller (`aws_run.run_pass`, task 8), not inside refund_decide_tooluse. Per the design
the caller catches the failure, prints the reason, and decides through
bedrock.refund_decide. So for this task the contract is:

  * refund_decide_tooluse does NOT swallow a backend failure -- when the tool-use loop is
    unavailable (converse_tool raises), the error PROPAGATES cleanly so the caller can fall
    back; and
  * bedrock.refund_decide (the fallback target the caller uses) produces a decision with a
    reason line available to print.

This is a smoke test (1-3 example cases), not an input-varying property. Both bedrock
seams are faked so no boto3/credentials are used. The full try/fallback wiring is exercised
in task 8 (run_pass); here we confirm the two halves the caller relies on.

Validates: Requirements 3.4
"""

from __future__ import annotations

import os
import sys

os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import apps, bedrock, consumers  # noqa: E402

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


TICKET = {
    "ticket_id": "T-100001",
    "product_id": "P-10001",
    "transcript": "i want to return the Trail Runner 1000, order #A-12345",
}
PRODUCTS_V2 = {"P-10001": {"product_id": "P-10001", "name": "Trail Runner 1000",
                           "return_class": "final_sale", "description": "final sale item"}}


def test_tooluse_unavailable_propagates_cleanly() -> None:
    """When the tool-use loop is unavailable, refund_decide_tooluse propagates the error
    (it does not swallow it) so the caller can fall back."""
    original = bedrock.converse_tool

    class _BackendUnavailable(Exception):
        pass

    def fake_raise(*args, **kwargs):
        raise _BackendUnavailable("bedrock-runtime unreachable: no credentials")

    bedrock.converse_tool = fake_raise  # type: ignore[assignment]
    propagated = None
    try:
        apps.refund_decide_tooluse(TICKET, PRODUCTS_V2, "return policy")
    except _BackendUnavailable as exc:
        propagated = exc
    except Exception as exc:  # noqa: BLE001
        propagated = exc
    finally:
        bedrock.converse_tool = original  # type: ignore[assignment]

    check(isinstance(propagated, _BackendUnavailable),
          "tool-use unavailability propagates cleanly (caller can catch and fall back)")
    check(propagated is not None and "unreachable" in str(propagated),
          "the propagated error names the reason (available for the caller to print)")


def test_converse_fallback_produces_a_decision_with_a_reason() -> None:
    """bedrock.refund_decide (the caller's fallback target) produces a decision with a
    printable reason line, so the sample still gets answered."""
    original = bedrock.converse

    def fake_converse(system_text, user_text, *, model_id=None, cache_system=False,
                      max_tokens=256, temperature=0.0):
        # A clean fallback verdict the parser can read.
        return bedrock.ConverseResult(
            text='Denied, this item is final sale.\n{"refund_approved": false}',
            input_tokens=60, output_tokens=15)

    bedrock.converse = fake_converse  # type: ignore[assignment]
    try:
        tool_product = {"product_id": TICKET["product_id"],
                        "return_class": PRODUCTS_V2["P-10001"]["return_class"],
                        "_version": "v2"}
        decision, usage = bedrock.refund_decide(TICKET, tool_product, "return policy")
    finally:
        bedrock.converse = original  # type: ignore[assignment]

    check(decision["refund_approved"] is False,
          "fallback decision reads the verdict from the Converse text")
    check(bool(decision["reason"]),
          "fallback decision carries a non-empty reason line available to print")
    check(set(decision) == {"ticket_id", "product_id", "refund_approved", "answer_how",
                            "reason", "return_class", "tool_snapshot_version"},
          "fallback decision shape matches the tool-use decision shape")
    check(isinstance(usage, consumers.Usage), "fallback returns a Usage for the cost model")


def main() -> int:
    print("test_refund_fallback: unavailable tool-use loop falls back and still answers")
    test_tooluse_unavailable_propagates_cleanly()
    test_converse_fallback_produces_a_decision_with_a_reason()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all refund fallback checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
