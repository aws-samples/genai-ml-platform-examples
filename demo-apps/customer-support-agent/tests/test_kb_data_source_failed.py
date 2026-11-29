"""Test: a FAILED managed-KB data source is reported, not ingested, and never reused.

Credential-free and dependency-free, matching test_kb_data_source_idempotent.py. Run with:

    ./.venv/bin/python -m tests.test_kb_data_source_failed

CreateDataSource is async, and it can land in FAILED. Ingestion from a FAILED source is
impossible: start_ingestion_job answers `ConflictException: You cannot start a ...`. Two
bugs followed from treating FAILED as "not AVAILABLE yet, carry on":

  1. setup_chat_kb called start_ingestion_job anyway, so the reported reason led with a
     generic ConflictException and truncated the service's own explanation out of the
     message. The one field that says WHY the source failed, `dataSource.failureReasons`,
     was never read.
  2. FAILED was missing from `_DS_UNUSABLE_STATUSES`, so the NEXT run found the failed
     source by name, reused it, and conflicted on ingestion again. A permanent loop that
     no amount of re-running escapes.

This test drives the guard-on branch with a fake bedrock-agent client (no boto3/creds) and
asserts: ingestion is not attempted, failureReasons reaches the reason and the handle, and
a failed source is abandoned in favour of a fresh create on a later run.

Validates: Requirements 1.1, 6.3, 7.1
"""

from __future__ import annotations

import os
import sys

os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import apps, config  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0

# The kind of text the service actually returns for a failed S3 connector.
_REASONS = ["S3 bucket aim363-demo-bucket is not accessible by the knowledge base role",
            "AccessDenied on s3:ListBucket"]


def check(cond: bool, msg: str) -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  ok    {msg}")
    else:
        FAILURES.append(msg)
        print(f"  FAIL  {msg}")


class _FailingDSAgent:
    """bedrock-agent stand-in whose data source goes FAILED with failureReasons.

    The KB already exists and is ACTIVE, so the test isolates the data-source branch.
    `existing_ds` seeds list_data_sources. start_ingestion_job raises the real
    ConflictException text if it is ever reached, which is the thing under test.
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
        # The service returns FAILED even though it is absent from the DataSourceStatus
        # enum in the installed model, which is exactly the case that slipped through.
        return {"dataSource": {"status": "FAILED", "failureReasons": list(_REASONS)}}

    def start_ingestion_job(self, **kwargs):
        self.calls.append("start_ingestion_job")
        raise RuntimeError("ConflictException: You cannot start an ingestion job for a "
                           "data source that is not available")


def _products_v2() -> dict[str, dict]:
    return {"P-1": {"product_id": "P-1", "return_class": "standard_30d"}}


def _run_with(agent) -> object:
    """Drive setup_chat_kb guard-on with the fake agent, stubbed role, no-op sleep."""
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


def test_failed_data_source_skips_ingestion_and_reports_reasons() -> None:
    """A fresh source landing in FAILED: no ingestion attempt, failureReasons reported."""
    agent = _FailingDSAgent(config.AWS.kb_name, [])
    status = _run_with(agent)

    check(status.available is False, "available=False when the data source is FAILED")
    check("start_ingestion_job" not in agent.calls,
          "start_ingestion_job was NOT called for a FAILED data source")
    check("FAILED" in status.reason,
          "the reason names the FAILED status as the primary problem")
    check(all(r in status.reason for r in _REASONS),
          "the reason carries the service failureReasons verbatim")
    check("ConflictException" not in status.reason,
          "the reason is NOT a generic ConflictException from the doomed ingestion call")
    check(status.handle.get("data_source_failure_reasons") == _REASONS,
          "the handle records failureReasons as structured data")
    check(status.handle.get("data_source_status") == "FAILED",
          "the handle records the observed data source status")


def test_failed_data_source_is_not_reused_on_rerun() -> None:
    """A FAILED source with the base name is abandoned, not reused: a fresh create happens."""
    base = _base_name()
    agent = _FailingDSAgent(
        config.AWS.kb_name,
        [{"dataSourceId": "ds-failed-1", "name": base, "status": "FAILED"}])
    status = _run_with(agent)

    check("create_data_source" in agent.calls,
          "create_data_source WAS called: the FAILED source is not reused")
    check(agent.created_with_name is not None and agent.created_with_name != base,
          f"created under a suffixed name, not the occupied base name "
          f"(got {agent.created_with_name})")
    check(status.handle.get("data_source_id") == "ds-new-999",
          "the handle carries the freshly created data_source_id, not ds-failed-1")
    check("FAILED" in apps._DS_UNUSABLE_STATUSES,
          "FAILED is registered as an unusable status")


def main() -> int:
    print("test_kb_data_source_failed: FAILED data source reported, not ingested, not reused")
    test_failed_data_source_skips_ingestion_and_reports_reasons()
    test_failed_data_source_is_not_reused_on_rerun()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all FAILED-data-source checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
