#!/usr/bin/env python3
"""Property test: the KB cost guard defaults off and plan-only creates nothing.

Credential-free and dependency-free, matching local_checks.py / test_refund_miss.py.
Run with:

    ./.venv/bin/python -m tests.test_kb_guard_planonly

Property 1: Cost guards default off and plan-only creates nothing.
With the Chat_App cost guard (build_kb) OFF, over generated v2 product dicts, asserts:
  * setup_chat_kb returns available=False,
  * the plan is non-empty and names the create + managed S3 data-source + ingestion-job
    calls and the document count,
  * the resource handle is empty (nothing created),
  * NO create/data-source/ingestion call is issued -- enforced with a mocked bedrock-agent
    client that RAISES on any such call.

The guard is forced off deterministically by setting config.AWS.build_kb = False on the
module-level singleton (the same singleton setup_chat_kb reads), restored afterwards. The
bedrock-agent client is patched onto config.aws_client so no boto3/credentials are used;
because the guard is off, that client must never be reached.

Validates: Requirements 1.4, 6.1, 6.2
"""

from __future__ import annotations

import os
import random
import sys

os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import apps, config  # noqa: E402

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


class _ExplodingAgent:
    """A bedrock-agent stand-in that fails the test if any create/ingest is called.

    The guard-off path must create nothing, so reaching any of these methods is a bug.
    """

    def _boom(self, *args, **kwargs):
        raise AssertionError("guard-off path issued a create/ingest call")

    create_knowledge_base = _boom
    create_data_source = _boom
    start_ingestion_job = _boom
    get_data_source = _boom
    list_knowledge_bases = _boom

    def get_paginator(self, *args, **kwargs):
        raise AssertionError("guard-off path issued a create/ingest call")


def _gen_products_v2(rng: random.Random) -> dict[str, dict]:
    """A small v2 governed dict keyed by product_id, classes from RETURN_CLASSES."""
    n = rng.randint(1, 8)
    out: dict[str, dict] = {}
    for _ in range(n):
        pid = f"P-{rng.randint(10000, 99999)}"
        out[pid] = {
            "product_id": pid,
            "name": f"item {pid}",
            "return_class": rng.choice(config.RETURN_CLASSES),
            "description": "desc",
        }
    return out


def test_guard_off_is_plan_only_and_creates_nothing() -> None:
    """Over generated product dicts with build_kb off: available=False, non-empty plan,
    empty handle, and no create/ingest call reaches the (exploding) client."""
    rng = random.Random(20261203)
    saved_guard = config.AWS.build_kb
    saved_client = config.aws_client
    config.AWS.build_kb = False
    config.aws_client = lambda service: _ExplodingAgent()  # type: ignore[assignment]

    all_unavailable = True
    all_plan_nonempty = True
    all_handle_empty = True
    all_plan_named_calls = True
    all_doc_count = True
    no_raise = True
    try:
        for _ in range(160):
            products_v2 = _gen_products_v2(rng)
            try:
                status = apps.setup_chat_kb(products_v2)
            except AssertionError:
                no_raise = False
                continue
            if status.available is not False:
                all_unavailable = False
            if not status.plan:
                all_plan_nonempty = False
            if status.handle != {}:
                all_handle_empty = False
            calls = " ".join(status.plan.get("calls", []))
            if not ("create_knowledge_base" in calls
                    and "create_data_source" in calls
                    and "start_ingestion_job" in calls):
                all_plan_named_calls = False
            if status.plan.get("documents") != len(products_v2):
                all_doc_count = False
    finally:
        config.AWS.build_kb = saved_guard
        config.aws_client = saved_client  # type: ignore[assignment]

    check(no_raise, "guard-off path issued no create/data-source/ingest call")
    check(all_unavailable, "setup_chat_kb returns available=False when build_kb is off")
    check(all_plan_nonempty, "guard-off status carries a non-empty plan")
    check(all_handle_empty, "guard-off status carries an empty handle (created nothing)")
    check(all_plan_named_calls,
          "plan names create_knowledge_base + create_data_source + start_ingestion_job")
    check(all_doc_count, "plan document count equals len(products_v2)")


def main() -> int:
    print("test_kb_guard_planonly: KB cost guard off is plan-only and creates nothing")
    test_guard_off_is_plan_only_and_creates_nothing()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all KB guard plan-only checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
