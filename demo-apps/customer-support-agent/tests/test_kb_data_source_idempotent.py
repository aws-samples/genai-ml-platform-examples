#!/usr/bin/env python3
"""Test: setup_chat_kb is idempotent on the managed S3 data source across re-runs.

Credential-free and dependency-free, matching test_kb_wait_active.py. Run with:

    ./.venv/bin/python -m tests.test_kb_data_source_idempotent

create_data_source raises ConflictException if a data source with the base name
(`<kb_name>-s3`) already exists on the KB. That happens on any re-run of a previously
successful setup, and -- worse -- a managed-KB data source stays DELETING for minutes after
a teardown, so its name is NOT freed even though it is on its way out. setup_chat_kb must
therefore, before create_data_source:

  1. REUSE an existing data source with the base name when it is in a usable (non-delete)
     status -- no second create, no ConflictException.
  2. When the base name is occupied by a DELETING / DELETE_FAILED data source, CREATE with a
     unique run-suffixed name so a re-run proceeds immediately instead of blocking for
     minutes or failing on ConflictException.
  3. When no data source with the base name exists, CREATE with the base name.

This test drives the guard-on branch with a fake bedrock-agent client (no boto3/creds), a
stubbed resolve_execution_role, and a no-op sleep, and asserts the three cases.

Validates: Requirements 1.1, 6.3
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
    """A bedrock-agent stand-in for an already-ACTIVE KB with a scripted data-source list.

    A KB with the configured name already exists (reuse-by-name), returned ACTIVE at once,
    so the test focuses purely on the data-source branch. `existing_ds` is the list
    list_data_sources returns (each a dict with dataSourceId/name/status). create_data_source
    records the name it was asked to create.
    """

    def __init__(self, kb_name: str, existing_ds: list[dict]) -> None:
        self._kb_name = kb_name
        self._existing_ds = existing_ds
        self.calls: list[str] = []
        self.created_with_name: str | None = None

    def get_paginator(self, *a, **k):
        raise RuntimeError("no paginator")  # -> single list call fallback

    def list_knowledge_bases(self, *a, **k):
        return {"knowledgeBaseSummaries":
                [{"name": self._kb_name, "knowledgeBaseId": "kb-existing-1"}]}

    def get_knowledge_base(self, knowledgeBaseId=None, **kwargs):
        return {"knowledgeBase": {"status": "ACTIVE"}}

    def list_data_sources(self, knowledgeBaseId=None, **kwargs):
        self.calls.append("list_data_sources")
        return {"dataSourceSummaries": self._existing_ds}

    def create_data_source(self, **kwargs):
        self.calls.append("create_data_source")
        self.created_with_name = kwargs.get("name")
        return {"dataSource": {"dataSourceId": "ds-new-999"}}

    def get_data_source(self, knowledgeBaseId=None, dataSourceId=None, **kwargs):
        return {"dataSource": {"status": "AVAILABLE"}}

    def start_ingestion_job(self, **kwargs):
        self.calls.append("start_ingestion_job")
        return {"ingestionJob": {"ingestionJobId": "ij-1"}}


def _products_v2() -> dict[str, dict]:
    return {"P-1": {"product_id": "P-1", "return_class": "standard_30d"}}


def _run_with(agent: _FakeAgent):
    """Drive setup_chat_kb guard-on with the fake agent, stubbed role, no-op sleep.

    Also stubs _bucket_owner_account_id so the S3-connector owner-account resolution does not
    need creds, and forces build_kb on. Everything is restored afterwards.
    """
    saved_guard = config.AWS.build_kb
    saved_client = config.aws_client
    saved_role = config.resolve_execution_role
    saved_kb_role = config.resolve_kb_role
    saved_sleep = apps.time.sleep
    saved_owner = apps._bucket_owner_account_id

    config.AWS.build_kb = True
    config.aws_client = lambda service: agent  # type: ignore[assignment]
    config.resolve_execution_role = lambda *a, **k: "arn:aws:iam::123456789012:role/Fake"  # type: ignore[assignment]
    # setup_chat_kb resolves the BEDROCK knowledge base role, not the SageMaker
    # execution role: they have different trust policies and different resolvers.
    config.resolve_kb_role = lambda *a, **k: "arn:aws:iam::123456789012:role/Fake"  # type: ignore[assignment]
    apps.time.sleep = lambda *_a, **_k: None  # type: ignore[assignment]
    apps._bucket_owner_account_id = lambda cfg: "123456789012"  # type: ignore[assignment]
    try:
        return apps.setup_chat_kb(_products_v2())
    finally:
        config.AWS.build_kb = saved_guard
        config.aws_client = saved_client  # type: ignore[assignment]
        config.resolve_execution_role = saved_role  # type: ignore[assignment]
        config.resolve_kb_role = saved_kb_role  # type: ignore[assignment]
        apps.time.sleep = saved_sleep  # type: ignore[assignment]
        apps._bucket_owner_account_id = saved_owner  # type: ignore[assignment]


def _base_name() -> str:
    return f"{config.AWS.kb_name}-s3"


def test_reuses_existing_available_data_source() -> None:
    """An AVAILABLE data source with the base name is reused: no create_data_source."""
    base = _base_name()
    agent = _FakeAgent(config.AWS.kb_name,
                       [{"dataSourceId": "ds-old-1", "name": base, "status": "AVAILABLE"}])
    status = _run_with(agent)

    check(status.available is True, "available=True reusing the existing data source")
    check(status.handle.get("data_source_id") == "ds-old-1",
          "handle carries the REUSED data_source_id (ds-old-1)")
    check("create_data_source" not in agent.calls,
          "create_data_source was NOT called when a usable data source exists")


def test_suffixes_when_base_name_is_deleting() -> None:
    """The base name occupied by a DELETING data source: create with a suffixed name."""
    base = _base_name()
    agent = _FakeAgent(config.AWS.kb_name,
                       [{"dataSourceId": "ds-deleting-1", "name": base, "status": "DELETING"}])
    status = _run_with(agent)

    check(status.available is True, "available=True by creating a suffixed data source")
    check("create_data_source" in agent.calls,
          "create_data_source WAS called (the deleting one is not reused)")
    check(agent.created_with_name is not None and agent.created_with_name != base,
          f"created with a suffixed name, not the stuck base name (got {agent.created_with_name})")
    check(agent.created_with_name is not None and agent.created_with_name.startswith(base + "-"),
          "the suffixed name extends the base name")
    check(status.handle.get("data_source_id") == "ds-new-999",
          "handle carries the newly created data_source_id")


def test_creates_base_name_when_none_exists() -> None:
    """No data source with the base name exists: create with the base name."""
    base = _base_name()
    agent = _FakeAgent(config.AWS.kb_name, [])  # empty list
    status = _run_with(agent)

    check(status.available is True, "available=True creating a fresh data source")
    check("create_data_source" in agent.calls, "create_data_source was called")
    check(agent.created_with_name == base,
          f"created with the base name when the name is free (got {agent.created_with_name})")


def main() -> int:
    print("test_kb_data_source_idempotent: setup_chat_kb reuse / suffix / create")
    test_reuses_existing_available_data_source()
    test_suffixes_when_base_name_is_deleting()
    test_creates_base_name_when_none_exists()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all data-source idempotency checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
