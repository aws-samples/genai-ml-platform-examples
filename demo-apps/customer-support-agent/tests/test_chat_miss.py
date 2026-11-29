#!/usr/bin/env python3
"""Property test: an unreadable chat answer is a Miss, never gold-derived.

Credential-free and dependency-free, matching local_checks.py / test_refund_miss.py.
Run with:

    ./.venv/bin/python -m tests.test_chat_miss

Property 3: An unreadable answer is a Miss, never gold-derived.
chat_answer_kb queries the managed knowledge base with `retrieve` and reads the verdict
from the returned passages. Here the bedrock-agent-runtime client is faked so `retrieve`
returns passages with NO readable refund_eligible verdict (empty, chatty-without-verdict,
malformed JSON, wrong key) across many generated inputs. Asserts, for every input:
  * refund_eligible is None (a Miss),
  * answer_how == bedrock.HOW_UNDETERMINED,
  * refund_eligible != the gold value -- so an unreadable answer can never be scored as a
    correct (or eligible) refund. Because refund_eligible is None, this holds for gold
    True and gold False alike,
  * the answer keys match bedrock.chat_answer exactly and source_version == "v2".

No boto3 and no credentials: config.aws_client is patched to return a fake runtime whose
`retrieve` never touches AWS.

Validates: Requirements 7.1, 7.3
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


# Passage texts a retrieve might return that carry NO readable refund_eligible verdict.
UNREADABLE = [
    "",                                     # no passages -> empty text
    "   \n  ",                              # whitespace only
    "This product ships in a blue box.",    # prose, no verdict word
    "The customer contacted us last week.", # prose, no verdict word
    '{"refund_eligible":',                  # malformed JSON, truncated
    '{"color": "blue"}',                    # well-formed JSON, wrong key
]


class _FakeRuntime:
    """A bedrock-agent-runtime stand-in whose `retrieve` returns fixed passages."""

    def __init__(self, passage_text: str):
        self._passage_text = passage_text

    def retrieve(self, *, knowledgeBaseId, retrievalQuery, **kwargs):  # noqa: N803
        # **kwargs so the fake tolerates the real call's retrievalConfiguration
        # (managed knowledge bases need managedSearchConfiguration) without this test
        # having to track every search option the production path sets.
        if not self._passage_text.strip():
            return {"retrievalResults": []}
        return {"retrievalResults": [{"content": {"text": self._passage_text}}]}


def test_unreadable_passage_is_a_miss() -> None:
    """Across generated product ids x unreadable passages x both gold values: None +
    UNDETERMINED, and refund_eligible never equals the gold value."""
    rng = random.Random(20261203)
    saved_client = config.aws_client

    all_none = True
    all_undetermined = True
    never_gold = True
    contract_ok = True

    try:
        for _ in range(180):
            product_id = f"P-{rng.randint(10000, 99999)}"
            question = rng.choice(["Can I return this item?", "Is this refundable?"])
            passage = rng.choice(UNREADABLE)
            config.aws_client = (  # type: ignore[assignment]
                lambda service, _p=passage: _FakeRuntime(_p))
            status = apps.BackendStatus(
                name="chat", available=True,
                handle={"knowledge_base_id": "kb-123", "data_source_id": "ds-123"})

            answer, usage = apps.chat_answer_kb(product_id, question, status)

            if answer["refund_eligible"] is not None:
                all_none = False
            if answer["answer_how"] != bedrock.HOW_UNDETERMINED:
                all_undetermined = False
            for gold in (True, False):
                if answer["refund_eligible"] == gold:
                    never_gold = False
            if (set(answer) != {"product_id", "return_class", "refund_eligible",
                                "answer_how", "message", "source_version"}
                    or answer["source_version"] != "v2"
                    or answer["product_id"] != product_id
                    or not isinstance(usage, consumers.Usage)):
                contract_ok = False
    finally:
        config.aws_client = saved_client  # type: ignore[assignment]

    check(all_none, "unreadable passage -> refund_eligible is None (a Miss)")
    check(all_undetermined, "unreadable passage -> answer_how is HOW_UNDETERMINED")
    check(never_gold, "refund_eligible never equals the gold value (never gold-derived)")
    check(contract_ok, "answer keys match chat_answer exactly; source_version is v2")


def main() -> int:
    print("test_chat_miss: unreadable chat answer is a Miss, never gold-derived")
    test_unreadable_passage_is_a_miss()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all chat miss checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
