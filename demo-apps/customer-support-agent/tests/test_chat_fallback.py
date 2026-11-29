#!/usr/bin/env python3
"""Smoke test: an unavailable chat KB backend falls back and still answers.

Credential-free and dependency-free, matching local_checks.py / test_refund_fallback.py.
Run with:

    ./.venv/bin/python -m tests.test_chat_fallback

Property 7: Unavailable backend falls back and still answers.

Fallback boundary (design "Error handling and fallbacks"): the fallback WIRING lives in
the caller (`aws_run.run_pass`, task 8), not inside chat_answer_kb -- the same boundary
decision the refund path made in task 4.4. So for this task the contract is:

  * setup_chat_kb surfaces an unavailable backend as BackendStatus(available=False) with a
    reason line available for the caller to print (not an exception); and
  * bedrock.chat_answer (the fallback target the caller uses when the KB is unavailable)
    produces an answer with a message line available to print, so the sample still gets
    answered.

This is a smoke test (1-3 example cases), not an input-varying property. The Converse seam
is faked so no boto3/credentials are used. The full try/fallback wiring is exercised in
task 8 (run_pass); here we confirm the two halves the caller relies on.

Validates: Requirements 1.5
"""

from __future__ import annotations

import os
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


PRODUCT = {"product_id": "P-10001", "name": "Trail Runner 1000",
           "return_class": "final_sale", "description": "final sale item, no returns",
           "_version": "v2"}


def test_unavailable_backend_is_a_status_not_an_exception() -> None:
    """A create failure surfaces as BackendStatus(available=False) with a printable
    reason, so the caller can print it and fall back (rather than a crash)."""
    saved_guard = config.AWS.build_kb
    saved_client = config.aws_client
    saved_role = config.resolve_execution_role
    saved_kb_role = config.resolve_kb_role

    class _FailingAgent:
        def get_paginator(self, *args, **kwargs):
            raise RuntimeError("no paginator")

        def list_knowledge_bases(self, *args, **kwargs):
            return {"knowledgeBaseSummaries": []}

        def create_knowledge_base(self, *args, **kwargs):
            raise RuntimeError("bedrock-agent unreachable: no credentials")

    config.AWS.build_kb = True  # force the guard-on branch so create is attempted
    config.aws_client = lambda service: _FailingAgent()  # type: ignore[assignment]
    # Stub both roles so setup reaches create_knowledge_base rather than short-circuiting
    # on "no role" (this test is about the create-failure -> fallback path). setup_chat_kb
    # resolves the BEDROCK knowledge base role; resolve_execution_role is stubbed too so
    # the test does not depend on which resolver the KB path happens to use.
    config.resolve_execution_role = (  # type: ignore[assignment]
        lambda *a, **k: "arn:aws:iam::123456789012:role/Fake")
    config.resolve_kb_role = (  # type: ignore[assignment]
        lambda *a, **k: "arn:aws:iam::123456789012:role/Fake")
    try:
        status = apps.setup_chat_kb({PRODUCT["product_id"]: PRODUCT})
    finally:
        config.AWS.build_kb = saved_guard
        config.aws_client = saved_client  # type: ignore[assignment]
        config.resolve_execution_role = saved_role  # type: ignore[assignment]
        config.resolve_kb_role = saved_kb_role  # type: ignore[assignment]

    check(status.available is False,
          "an unreachable KB backend surfaces as available=False (not an exception)")
    check("unreachable" in status.reason,
          "the status reason names the cause (available for the caller to print)")
    check(status.handle == {}, "a failed setup created nothing (empty handle)")


def test_converse_fallback_produces_an_answer_with_a_message() -> None:
    """bedrock.chat_answer (the caller's fallback target) produces an answer with a
    printable message line, so the sample still gets answered."""
    original = bedrock.converse

    def fake_converse(system_text, user_text, *, model_id=None, cache_system=False,
                      max_tokens=256, temperature=0.0):
        # A clean fallback verdict the parser can read.
        return bedrock.ConverseResult(
            text='Not eligible, this item is final sale.\n{"refund_eligible": false}',
            input_tokens=70, output_tokens=12)

    bedrock.converse = fake_converse  # type: ignore[assignment]
    try:
        answer, usage = bedrock.chat_answer(PRODUCT, "return policy text")
    finally:
        bedrock.converse = original  # type: ignore[assignment]

    check(answer["refund_eligible"] is False,
          "fallback answer reads the verdict from the Converse text")
    check(bool(answer["message"]),
          "fallback answer carries a non-empty message line available to print")
    check(set(answer) == {"product_id", "return_class", "refund_eligible", "answer_how",
                          "message", "source_version"},
          "fallback answer shape matches the chat_answer_kb answer shape")
    check(isinstance(usage, consumers.Usage), "fallback returns a Usage for the cost model")


def main() -> int:
    print("test_chat_fallback: unavailable chat KB backend falls back and still answers")
    test_unavailable_backend_is_a_status_not_an_exception()
    test_converse_fallback_produces_an_answer_with_a_message()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all chat fallback checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
