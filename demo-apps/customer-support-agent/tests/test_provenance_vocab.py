#!/usr/bin/env python3
"""Property test: provenance vocabulary is preserved across backends.

Credential-free and dependency-free, matching local_checks.py / test_refund_miss.py.
Run with:

    ./.venv/bin/python -m tests.test_provenance_vocab

Property 4: Provenance vocabulary is preserved across backends.
Over generated model outputs, runs `aws_run.run_pass` BOTH without backends (the Converse
path) and with available backends (the apps path), faking every model seam to emit answers
with a wide range of `answer_how` values -- clean JSON, heuristic prose, and unreadable
output (HOW_UNDETERMINED for chat/refund, unparseable text for triage). Asserts:
  * every produced `answer_how` recorded in the pass's `provenance` is in the workload's
    clean-or-undetermined vocabulary (chat/refund: json|heuristic|undetermined; triage:
    strict|lenient|unparsed), so `provenance_rate` computes on any run;
  * `provenance_rate` returns the SAME shape (keys, types) whether backends were used or
    not, so `record_metrics` reads it identically (Req 7.2).

All seams are faked (apps.chat_answer_kb / apps.triage_classify_qwen /
apps.refund_decide_tooluse and bedrock.chat_answer / bedrock.triage_classify /
bedrock.refund_decide), so NO boto3/credentials are used. The dataset is sized down and
regenerated once via the SIZING singleton.

Validates: Requirements 1.6, 2.6, 3.6, 7.2
"""

from __future__ import annotations

import os
import random
import sys

os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import aws_run, bedrock, config, consumers, source  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0

# The vocabulary provenance_rate keys on. chat/refund answer_how comes straight from the
# answer dict; triage's "how" comes from aws_run._grade_queue (strict|lenient|unparsed).
CHAT_REFUND_VOCAB = {bedrock.HOW_JSON, bedrock.HOW_HEURISTIC, bedrock.HOW_UNDETERMINED}
TRIAGE_VOCAB = {"strict", "lenient", "unparsed"}


def check(cond: bool, msg: str) -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  ok    {msg}")
    else:
        FAILURES.append(msg)
        print(f"  FAIL  {msg}")


# A pool of triage prediction texts spanning strict / lenient / unparsed outcomes.
_TRIAGE_TEXTS = [
    '{"queue":"returns_specialist","priority":"P2","policy_citation":"RP-2026-01#1.1"}',  # strict
    '{"queue": "general_inquiry", oops malformed',                                         # lenient
    "i think this should probably go somewhere reasonable",                               # unparsed
    "",                                                                                    # unparsed
]
# A pool of chat/refund verdict texts spanning json / heuristic / undetermined.
_BOOL_TEXTS = [
    '{"refund_eligible": true}',                 # json (chat)
    '{"refund_approved": false}',                # json (refund)
    "Yes, this item is eligible for a refund.",  # heuristic
    "This item is final sale.",                  # heuristic (strong negative)
    "hmm, let me get back to you on that",       # undetermined
    "",                                          # undetermined
]


def _make_fakes(rng: random.Random):
    """Build faked seams that emit varied answer_how by running the REAL parsers over a
    randomly chosen text. Using the real parsers (bedrock._extract_bool /
    _extract_json_object + aws_run._grade_queue) guarantees the how values are exactly what
    the production code would record -- the test asserts they stay in-vocabulary."""

    def fake_chat(product, policy_text, question="Can I return this item?", cache=True):
        text = rng.choice(_BOOL_TEXTS)
        got = bedrock._extract_bool(text, "refund_eligible")
        ans = {"product_id": product.get("product_id", "?"),
               "return_class": product.get("return_class", ""),
               "refund_eligible": got.value, "answer_how": got.how,
               "message": "", "source_version": "v2"}
        return ans, consumers.Usage()

    def fake_chat_kb(product_id, question, status, *, gp=None):
        text = rng.choice(_BOOL_TEXTS)
        got = bedrock._extract_bool(text, "refund_eligible")
        ans = {"product_id": product_id, "return_class": "",
               "refund_eligible": got.value, "answer_how": got.how,
               "message": "", "source_version": "v2"}
        return ans, consumers.Usage()

    def fake_triage(ticket, indexed_product, policy_index, cache=True):
        return bedrock._extract_json_object(rng.choice(_TRIAGE_TEXTS)), consumers.Usage()

    def fake_triage_qwen(ticket, indexed_product, policy_index, status):
        return bedrock._extract_json_object(rng.choice(_TRIAGE_TEXTS)), consumers.Usage()

    def fake_refund(ticket, tool_product, policy_text, cache=True):
        text = rng.choice(_BOOL_TEXTS)
        got = bedrock._extract_bool(text, "refund_approved")
        d = {"ticket_id": ticket["ticket_id"], "product_id": ticket["product_id"],
             "refund_approved": got.value, "answer_how": got.how, "reason": "",
             "tool_snapshot_version": tool_product.get("_version", "?")}
        return d, consumers.Usage()

    def fake_refund_tool(ticket, products_v2, policy_text, *, model_id=None):
        text = rng.choice(_BOOL_TEXTS)
        got = bedrock._extract_bool(text, "refund_approved")
        d = {"ticket_id": ticket["ticket_id"], "product_id": ticket["product_id"],
             "refund_approved": got.value, "answer_how": got.how, "reason": "",
             "tool_snapshot_version": "v2"}
        return d, consumers.Usage()

    return {"chat": fake_chat, "chat_kb": fake_chat_kb, "triage": fake_triage,
            "triage_qwen": fake_triage_qwen, "refund": fake_refund,
            "refund_tool": fake_refund_tool}


PROV_RATE_KEYS = {"per_workload", "overall", "answers", "from_model"}


def _assert_res(res: dict, label: str) -> None:
    """Every recorded answer_how is in-vocabulary, and provenance_rate has the right shape."""
    prov = res["provenance"]
    chat_ok = set(prov["chat"]).issubset(CHAT_REFUND_VOCAB)
    refund_ok = set(prov["refund"]).issubset(CHAT_REFUND_VOCAB)
    triage_ok = set(prov["triage"]).issubset(TRIAGE_VOCAB)
    check(chat_ok, f"[{label}] chat answer_how values stay in json|heuristic|undetermined")
    check(refund_ok, f"[{label}] refund answer_how values stay in json|heuristic|undetermined")
    check(triage_ok, f"[{label}] triage how values stay in strict|lenient|unparsed")

    p = aws_run.provenance_rate(res)
    check(set(p) == PROV_RATE_KEYS, f"[{label}] provenance_rate returns the expected keys")
    check(isinstance(p["per_workload"], dict) and set(p["per_workload"]) == {"chat", "triage", "refund"},
          f"[{label}] provenance_rate per_workload covers chat/triage/refund")
    check(isinstance(p["overall"], float) and 0.0 <= p["overall"] <= 1.0,
          f"[{label}] provenance_rate overall is a fraction in [0, 1]")


def main() -> int:
    print("test_provenance_vocab: answer_how stays in-vocabulary with and without backends")

    saved = {
        "chat": bedrock.chat_answer, "triage": bedrock.triage_classify,
        "refund": bedrock.refund_decide,
        "chat_kb": aws_run.apps.chat_answer_kb,
        "triage_qwen": aws_run.apps.triage_classify_qwen,
        "refund_tool": aws_run.apps.refund_decide_tooluse,
    }
    saved_seed = config.SIZING.seed
    saved_n_products = config.SIZING.n_products
    saved_n_tickets = config.SIZING.n_tickets

    config.SIZING.n_products = 120
    config.SIZING.n_tickets = 800
    config.SIZING.seed = 20261203

    v2 = source.generate(config.DATA_VERSION_AFTER)
    products = {p["product_id"]: p for p in v2.products}
    sample = aws_run.pick_sample(v2, 40)

    rng = random.Random(20261203)
    fakes = _make_fakes(rng)
    try:
        bedrock.chat_answer = fakes["chat"]            # type: ignore[assignment]
        bedrock.triage_classify = fakes["triage"]      # type: ignore[assignment]
        bedrock.refund_decide = fakes["refund"]        # type: ignore[assignment]
        aws_run.apps.chat_answer_kb = fakes["chat_kb"]           # type: ignore[assignment]
        aws_run.apps.triage_classify_qwen = fakes["triage_qwen"]  # type: ignore[assignment]
        aws_run.apps.refund_decide_tooluse = fakes["refund_tool"]  # type: ignore[assignment]

        # WITHOUT backends: every workload uses the Converse fakes.
        res_no = aws_run.run_pass(products, v2, sample, phase="prov-no-backends")
        _assert_res(res_no, "no-backends")

        # WITH available backends: chat + triage route through apps, refund through the
        # tool-use path (products_v2_for_tool supplied).
        backends = aws_run.Backends(
            chat=aws_run.apps.BackendStatus(name="chat", available=True),
            triage=aws_run.apps.BackendStatus(name="triage", available=True),
            refund_products=products)
        res_yes = aws_run.run_pass(products, v2, sample, phase="prov-with-backends",
                                   backends=backends)
        _assert_res(res_yes, "with-backends")

        # Shape parity: provenance_rate keys match across the two runs.
        check(set(aws_run.provenance_rate(res_no)) == set(aws_run.provenance_rate(res_yes)),
              "provenance_rate shape is identical with and without backends")
    finally:
        bedrock.chat_answer = saved["chat"]            # type: ignore[assignment]
        bedrock.triage_classify = saved["triage"]      # type: ignore[assignment]
        bedrock.refund_decide = saved["refund"]        # type: ignore[assignment]
        aws_run.apps.chat_answer_kb = saved["chat_kb"]           # type: ignore[assignment]
        aws_run.apps.triage_classify_qwen = saved["triage_qwen"]  # type: ignore[assignment]
        aws_run.apps.refund_decide_tooluse = saved["refund_tool"]  # type: ignore[assignment]
        config.SIZING.seed = saved_seed
        config.SIZING.n_products = saved_n_products
        config.SIZING.n_tickets = saved_n_tickets

    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all provenance-vocabulary checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
