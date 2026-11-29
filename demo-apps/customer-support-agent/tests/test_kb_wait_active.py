#!/usr/bin/env python3
"""Test: setup_chat_kb waits for the KB to reach ACTIVE before create_data_source.

Credential-free and dependency-free, matching local_checks.py / test_kb_guard_planonly.py.
Run with:

    ./.venv/bin/python -m tests.test_kb_wait_active

A managed KB is CREATING for a while after create_knowledge_base returns, so calling
create_data_source immediately raises ConflictException ("The Knowledge Base is not in a
valid status"). setup_chat_kb must poll get_knowledge_base until ACTIVE first. This test
drives the guard-on branch with a fake bedrock-agent client (no boto3/creds) and a stubbed
resolve_execution_role, and monkeypatches time.sleep to a no-op so the polling is instant.

The managed KB indexes its S3 data source with an ASYNC ingestion job, not an inline
document ingest, so the fake models create_data_source + get_data_source + start_ingestion_job.

Three cases:
  1. get_knowledge_base returns CREATING for the first N calls then ACTIVE:
     setup_chat_kb polls until ACTIVE and only THEN creates the managed S3 data source and
     starts ingestion, returning available=True with the handle (incl ingestion_job_id).
  2. get_knowledge_base returns FAILED: available=False with a reason naming the status,
     and create_data_source is NEVER called.
  3. status never leaves CREATING within a tiny timeout: available=False with a timeout
     reason, and create_data_source is NEVER called.

Validates: Requirements 1.1, 1.5
"""

from __future__ import annotations

import os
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


class _FakeAgent:
    """A bedrock-agent stand-in recording the call order.

    No KB with the configured name exists (empty list), so setup_chat_kb takes the
    fresh-create branch. get_knowledge_base returns a scripted sequence of statuses; a call
    past the end of the script repeats the last entry (so "never leaves CREATING" is
    modelled by an all-CREATING script). create_data_source / start_ingestion_job record
    that they ran; get_data_source reports the managed S3 source AVAILABLE at once.
    """

    def __init__(self, statuses: list[str]) -> None:
        self._statuses = statuses
        self.calls: list[str] = []
        self.get_kb_count = 0
        self.create_ds_called = False
        self.ingest_called = False

    # -- reuse-by-name discovery: no existing KB, so a fresh KB is created ------
    def get_paginator(self, *a, **k):
        raise RuntimeError("no paginator")  # -> single list call fallback

    def list_knowledge_bases(self, *a, **k):
        return {"knowledgeBaseSummaries": []}

    # -- create + poll + data source + ingest -----------------------------------
    def create_knowledge_base(self, **kwargs):
        self.calls.append("create_knowledge_base")
        return {"knowledgeBase": {"knowledgeBaseId": "kb-test-123"}}

    def get_knowledge_base(self, knowledgeBaseId=None, **kwargs):
        self.calls.append("get_knowledge_base")
        idx = min(self.get_kb_count, len(self._statuses) - 1)
        self.get_kb_count += 1
        return {"knowledgeBase": {"status": self._statuses[idx]}}

    def create_data_source(self, **kwargs):
        self.calls.append("create_data_source")
        self.create_ds_called = True
        return {"dataSource": {"dataSourceId": "ds-test-456"}}

    def get_data_source(self, knowledgeBaseId=None, dataSourceId=None, **kwargs):
        self.calls.append("get_data_source")
        return {"dataSource": {"status": "AVAILABLE"}}

    def start_ingestion_job(self, **kwargs):
        self.calls.append("start_ingestion_job")
        self.ingest_called = True
        return {"ingestionJob": {"ingestionJobId": "ij-test-789"}}


def _products_v2() -> dict[str, dict]:
    return {
        "P-1": {"product_id": "P-1", "name": "a", "return_class": "standard_30d",
                "description": "d1"},
        "P-2": {"product_id": "P-2", "name": "b", "return_class": "final_sale",
                "description": "d2"},
    }


def _run_with(agent: _FakeAgent, *, timeout_s: float, poll_s: float):
    """Drive setup_chat_kb guard-on with the fake agent, stubbed role, and no-op sleep.

    Patches config.aws_client -> the fake agent, config.resolve_execution_role -> a fake
    ARN, apps.time.sleep -> no-op (instant), and forces build_kb on. Also shrinks the
    KB-active poll window by wrapping _wait_kb_active with the given timeout/poll so the
    "never ACTIVE" case ends quickly. Everything is restored afterwards.
    """
    saved_guard = config.AWS.build_kb
    saved_client = config.aws_client
    saved_role = config.resolve_execution_role
    saved_kb_role = config.resolve_kb_role
    saved_sleep = apps.time.sleep
    saved_wait = apps._wait_kb_active

    config.AWS.build_kb = True
    config.aws_client = lambda service: agent  # type: ignore[assignment]
    config.resolve_execution_role = lambda *a, **k: "arn:aws:iam::123456789012:role/Fake"  # type: ignore[assignment]
    # setup_chat_kb resolves the BEDROCK knowledge base role, not the SageMaker
    # execution role: they have different trust policies and different resolvers.
    config.resolve_kb_role = lambda *a, **k: "arn:aws:iam::123456789012:role/Fake"  # type: ignore[assignment]
    apps.time.sleep = lambda *_a, **_k: None  # type: ignore[assignment]
    apps._wait_kb_active = (  # type: ignore[assignment]
        lambda ag, kb_id, timeout_s=timeout_s, poll_s=poll_s:
        saved_wait(ag, kb_id, timeout_s=timeout_s, poll_s=poll_s))
    try:
        return apps.setup_chat_kb(_products_v2())
    finally:
        config.AWS.build_kb = saved_guard
        config.aws_client = saved_client  # type: ignore[assignment]
        config.resolve_execution_role = saved_role  # type: ignore[assignment]
        config.resolve_kb_role = saved_kb_role  # type: ignore[assignment]
        apps.time.sleep = saved_sleep  # type: ignore[assignment]
        apps._wait_kb_active = saved_wait  # type: ignore[assignment]


def test_waits_until_active_then_creates_data_source() -> None:
    """CREATING x3 then ACTIVE: setup polls until ACTIVE, THEN creates the managed S3 data
    source and starts ingestion, returning available=True with the handle."""
    agent = _FakeAgent(["CREATING", "CREATING", "CREATING", "ACTIVE"])
    status = _run_with(agent, timeout_s=300.0, poll_s=5.0)

    check(agent.get_kb_count >= 4, "polled get_knowledge_base until ACTIVE (>= 4 times)")
    check(status.available is True, "available=True once the KB reaches ACTIVE")
    check(status.handle.get("knowledge_base_id") == "kb-test-123",
          "handle carries the created knowledge_base_id")
    check(status.handle.get("data_source_id") == "ds-test-456",
          "handle carries the created data_source_id")
    check(status.handle.get("ingestion_job_id") == "ij-test-789",
          "handle carries the started ingestion_job_id")
    check(agent.create_ds_called and agent.ingest_called,
          "create_data_source and start_ingestion_job ran after ACTIVE")
    check("start_ingestion_job" in agent.calls, "start_ingestion_job was called")
    # Order: the last get_knowledge_base must precede create_data_source, which must
    # precede start_ingestion_job.
    last_poll = max(i for i, c in enumerate(agent.calls) if c == "get_knowledge_base")
    ds_at = agent.calls.index("create_data_source")
    ingest_at = agent.calls.index("start_ingestion_job")
    check(last_poll < ds_at, "the ACTIVE poll happened BEFORE create_data_source")
    check(ds_at < ingest_at, "create_data_source happened BEFORE start_ingestion_job")


def test_failed_status_short_circuits_before_data_source() -> None:
    """FAILED: available=False with a reason naming the status; create_data_source never
    called."""
    agent = _FakeAgent(["CREATING", "FAILED"])
    status = _run_with(agent, timeout_s=300.0, poll_s=5.0)

    check(status.available is False, "available=False when the KB reaches FAILED")
    check("FAILED" in status.reason, "reason names the FAILED status")
    check("did not reach ACTIVE" in status.reason, "reason explains the KB never went ACTIVE")
    check(agent.create_ds_called is False, "create_data_source was NEVER called on failure")
    check("create_data_source" not in agent.calls, "no create_data_source in call log")


def test_timeout_short_circuits_before_data_source() -> None:
    """Status never leaves CREATING within a tiny timeout: available=False with a timeout
    reason; create_data_source never called."""
    agent = _FakeAgent(["CREATING"])  # repeats forever
    status = _run_with(agent, timeout_s=2.0, poll_s=1.0)  # 2 attempts, then timeout

    check(status.available is False, "available=False when the KB never reaches ACTIVE")
    check("timeout" in status.reason, "reason mentions a timeout")
    check("did not reach ACTIVE" in status.reason, "reason explains the KB never went ACTIVE")
    check(agent.create_ds_called is False, "create_data_source was NEVER called on timeout")
    check("create_data_source" not in agent.calls, "no create_data_source in call log")


def main() -> int:
    print("test_kb_wait_active: setup_chat_kb waits for KB ACTIVE before create_data_source")
    test_waits_until_active_then_creates_data_source()
    test_failed_status_short_circuits_before_data_source()
    test_timeout_short_circuits_before_data_source()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all KB wait-active checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
