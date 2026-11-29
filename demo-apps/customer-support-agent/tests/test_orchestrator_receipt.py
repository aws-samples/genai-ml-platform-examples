"""Test: a deployed orchestrator runtime is recorded, and never claimed when it wasn't.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_orchestrator_receipt

Two bugs this pins, both only reachable with DEMO_DEPLOY_ORCHESTRATOR=1:

  1. A LEAK. `route()` deploys a billable AgentCore runtime and the handle never left the
     function. Notebook 99 reads an "orchestration" key from the apps receipt that nothing
     ever wrote, so it always printed "none recorded; nothing to delete" and the runtime
     billed on with no record of its id. RouteResult now carries `runtime`, and notebook 05
     writes it to the receipt 99 reads.

  2. A FALSE CLAIM. The notebook printed "routed through the hosted AgentCore runtime"
     whenever the GUARD was on. But the guard-on path falls back to local routing when the
     real path raises (a missing permission, an AgentCore error), recording the reason as
     data. So a run that never reached AgentCore still announced a live runtime and printed
     a trace for it. `result.runtime` is the evidence of what actually happened, and is None
     on both the local path and a fallen-back guard-on run.

Validates: Requirements 6.3, 7.1, 7.3
"""

from __future__ import annotations

import dataclasses
import os
import pathlib
import sys

os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import config, orchestrator  # noqa: E402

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


_HANDLE = orchestrator.RuntimeHandle(
    agent_runtime_id="rt-abc",
    agent_runtime_arn="arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/rt-abc",
    endpoint_name="default", s3_bucket="bkt", s3_prefix="pre",
    role_arn="arn:aws:iam::111122223333:role/orch", reused=False)


def _caps() -> orchestrator.Capabilities:
    return orchestrator.Capabilities(
        chat_status=None, triage_status=None, products_v2={},
        policy_text="policy", policy_index="idx", indexed_products={})


def _request() -> dict:
    return {"prompt": "Can I get a refund for ticket T-1?",
            "ticket": {"ticket_id": "T-1", "product_id": "P-1", "customer_tier": "gold",
                       "repeat_contact_count": 0, "transcript": "refund please"},
            "product_id": "P-1"}


class _StubRefund:
    """Stub the refund capability for the duration of a route().

    These tests are about the runtime HANDLE, not about what a capability returns, and the
    real wrapper calls Bedrock. Restores the original on exit.
    """

    def __enter__(self):
        from reinvent_demo import apps, consumers

        self._apps = apps
        self._saved = apps.refund_decide_tooluse
        apps.refund_decide_tooluse = (  # type: ignore[assignment]
            lambda ticket, products, policy_text, **k: (
                {"refund_eligible": True, "policy_citation": "PP-2026-01#1.1"},
                consumers.Usage()))
        return self

    def __exit__(self, *exc):
        self._apps.refund_decide_tooluse = self._saved  # type: ignore[assignment]
        return False


def test_local_path_records_no_runtime() -> None:
    """Guard off: nothing deployed, so nothing to record and nothing to claim."""
    saved = config.AWS.deploy_orchestrator
    config.AWS.deploy_orchestrator = False
    try:
        with _StubRefund():
            res = orchestrator.route(_request(), _caps())
    finally:
        config.AWS.deploy_orchestrator = saved

    check(res.runtime is None, "runtime is None on the local path")
    check(res.route, f"the request still routed locally (route={res.route!r})")


def test_guard_on_fallback_does_not_claim_a_runtime() -> None:
    """Guard on but the real path raises: falls back, records the reason, claims nothing.

    This is the case the old notebook misreported as a live AgentCore run.
    """
    saved = config.AWS.deploy_orchestrator
    saved_deploy = orchestrator.deploy_orchestrator
    config.AWS.deploy_orchestrator = True
    orchestrator.deploy_orchestrator = (  # type: ignore[assignment]
        lambda **k: (_ for _ in ()).throw(RuntimeError("AccessDenied: CreateAgentRuntime")))
    try:
        with _StubRefund():
            res = orchestrator.route(_request(), _caps())
    finally:
        config.AWS.deploy_orchestrator = saved
        orchestrator.deploy_orchestrator = saved_deploy  # type: ignore[assignment]

    check(res.runtime is None,
          "runtime stays None when the real path failed, so the notebook cannot claim one")
    check("fell back to local" in res.reason,
          f"the fallback reason is recorded as data (got {res.reason!r})")
    check("AccessDenied" in res.reason,
          "the underlying cause survives in the reason")
    check(res.route, "the request still produced a routing decision")


def test_guard_on_success_carries_the_handle_out() -> None:
    """Guard on and deploy succeeds: the handle reaches the caller for teardown."""
    saved = config.AWS.deploy_orchestrator
    saved_deploy = orchestrator.deploy_orchestrator
    saved_invoke = orchestrator.invoke_orchestrator
    config.AWS.deploy_orchestrator = True
    orchestrator.deploy_orchestrator = lambda **k: (True, _HANDLE, "")  # type: ignore[assignment]

    from reinvent_demo import demo_capture

    orchestrator.invoke_orchestrator = (  # type: ignore[assignment]
        lambda h, r: ({"route": "refund", "tool_name": "decide_refund", "ok": True},
                      demo_capture.TraceRef(
                          mode="aws", synthetic=False,
                          agent_runtime_arn=_HANDLE.agent_runtime_arn,
                          runtime_session_id="sess-1", xray_trace_id="1-abc"), ""))
    try:
        res = orchestrator.route(_request(), _caps())
    finally:
        config.AWS.deploy_orchestrator = saved
        orchestrator.deploy_orchestrator = saved_deploy  # type: ignore[assignment]
        orchestrator.invoke_orchestrator = saved_invoke  # type: ignore[assignment]

    check(res.runtime is _HANDLE, "the deployed handle is carried out on the RouteResult")
    check(res.runtime.agent_runtime_id == "rt-abc", "with the id teardown needs")


def test_receipt_round_trips_into_teardown() -> None:
    """What 05 writes is exactly what 99 rebuilds, field for field."""
    record = dataclasses.asdict(_HANDLE)
    rebuilt = orchestrator.RuntimeHandle(
        agent_runtime_id=record.get("agent_runtime_id", ""),
        agent_runtime_arn=record.get("agent_runtime_arn", ""),
        endpoint_name=record.get("endpoint_name", "default"),
        s3_bucket=record.get("s3_bucket", ""),
        s3_prefix=record.get("s3_prefix", ""),
        role_arn=record.get("role_arn", ""),
        reused=record.get("reused", False))
    check(rebuilt == _HANDLE, "99's reconstruction equals the handle 05 recorded")

    actions = orchestrator.teardown_orchestrator(rebuilt, dry_run=True)["actions"]
    check(actions, f"a dry-run teardown has something to delete (got {len(actions)} actions)")
    check(any(a.get("id") == "rt-abc" for a in actions),
          "teardown addresses the recorded runtime id")

    reused = dataclasses.replace(_HANDLE, reused=True)
    reused_actions = orchestrator.teardown_orchestrator(reused, dry_run=True)["actions"]
    check(not any(a.get("would_delete") == "agent_runtime" for a in reused_actions),
          "a REUSED runtime is never deleted (Req 7.3)")


def test_notebooks_write_and_read_the_same_key() -> None:
    """05 writes `orchestration` into the apps receipt; 99 reads that key."""
    nb05 = pathlib.Path("nbsrc/05_aws_consumers_and_drift.py").read_text()
    nb99 = pathlib.Path("nbsrc/99_cleanup.py").read_text()

    # The write goes through config.update_receipt now, because assigning into a
    # freshly-built dict and replacing the file erased entries from earlier runs: an
    # AgentCore runtime recorded at Step 11 was wiped by the next run's Step 6 and left
    # billing with nothing pointing at it. See tests/test_receipt_merge.py.
    check('"orchestration": dataclasses.asdict(result.runtime)' in nb05,
          "05 records the orchestration key from the real runtime handle")
    check("config.update_receipt(" in nb05,
          "and writes it by merging, so it cannot erase another run's entries")
    check('apps_path.write_text(json.dumps(apps_receipt' not in nb05,
          "with no wholesale overwrite of the receipt left in the notebook")
    check('receipt.get("orchestration")' in nb99,
          "99 reads the orchestration key")
    check("result.runtime is not None" in nb05,
          "05 gates the claim and the receipt on result.runtime, not on the guard flag")
    check("config.AWS.deploy_orchestrator:\n    print(\"routed through" not in nb05,
          "05 no longer prints the AgentCore claim straight off the guard")


def main() -> int:
    print("test_orchestrator_receipt: runtime recorded for teardown, never falsely claimed")
    test_local_path_records_no_runtime()
    test_guard_on_fallback_does_not_claim_a_runtime()
    test_guard_on_success_carries_the_handle_out()
    test_receipt_round_trips_into_teardown()
    test_notebooks_write_and_read_the_same_key()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all orchestrator-receipt checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
