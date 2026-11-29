"""Test: a failed orchestrator deploy reports its reason and never claims a runtime.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_orchestrator_deploy_failure

The symptom that found this, straight from a live run with DEMO_DEPLOY_ORCHESTRATOR=1:

    routed through the hosted AgentCore runtime (DEMO_DEPLOY_ORCHESTRATOR=1):
      route            : cannot_route
      agent_runtime_arn:
      runtime_session  :
      xray_trace_id    :
      reused           : False

Every field blank under a headline claiming a hosted runtime, and no reason anywhere.
`route` unpacked `ok, handle, reason = deploy_fn(...)` and then never looked at `ok`. So a
deploy that failed and said why went on to invoke a handle with no arn, the empty result
became `cannot_route`, and `invoke_reason or reason` preferred the invoke error (a
symptom) over the deploy reason (the cause). The notebook keyed its headline on
`runtime is not None`, which a blank handle satisfies.

Three outcomes have to stay distinguishable, and two of them look like success if you
check only one field:

  deploy fails early   nothing was created -> no runtime carried, reason names the cause
  deploy fails late    create_agent_runtime already succeeded -> the runtime is BILLABLE
                       and must be carried for teardown, while the answer came from the
                       local supervisor
  deploy succeeds      invoke decides the route; the runtime is carried either way
"""

from __future__ import annotations

import os
import pathlib
import shutil
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "local")
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="aim363-orch-test-"))
os.environ["DEMO_STATE_DIR"] = str(_TMP)

from reinvent_demo import config, demo_capture, orchestrator  # noqa: E402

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


DEPLOY_REASON = ("no execution role resolved (set DEMO_SM_EXEC_ROLE or run inside the "
                 "SMUS project); falling back to local")


def _caps() -> orchestrator.Capabilities:
    """Capabilities with just enough for the local supervisor to answer a refund ask."""
    product = {"product_id": "P-1", "name": "Thing 1", "category": "audio",
               "season": "2026-FW", "return_class": "final_sale",
               "description": "A thing. Not returnable."}
    return orchestrator.Capabilities(
        chat_status=None, triage_status=None,
        products_v2={"P-1": product},
        policy_text="Final-sale items are not refundable.",
        policy_index="RP-2026-01#1.1 Eligibility window",
        indexed_products={"P-1": product})


def _request() -> dict:
    return {"prompt": "Can I get a refund for ticket T-1?",
            "ticket": {"ticket_id": "T-1", "product_id": "P-1",
                       "transcript": "I want a refund please", "customer_tier": "standard",
                       "repeat_contact_count": 0},
            "product_id": "P-1"}


class _Spy:
    """Stands in for deploy/invoke, recording whether invoke was reached at all."""

    def __init__(self, ok: bool, handle: orchestrator.RuntimeHandle, reason: str):
        self.ok, self.handle, self.reason = ok, handle, reason
        self.invoked = False

    def deploy(self, *, caps):
        return self.ok, self.handle, self.reason

    def invoke(self, handle, request):
        self.invoked = True
        trace = demo_capture.TraceRef(mode="aws", synthetic=False,
                                      agent_runtime_arn=handle.agent_runtime_arn,
                                      runtime_session_id="sess-1",
                                      xray_trace_id="1-abc-def")
        return ({"route": "refund", "tool_name": "decide_refund",
                 "refund_approved": False}, trace, "")


def _route_with(spy: _Spy):
    """Run route() with the guard on and the AgentCore seams replaced by the spy."""
    real_deploy = orchestrator.deploy_orchestrator
    real_invoke = orchestrator.invoke_orchestrator
    deploy_flag = config.AWS.deploy_orchestrator
    orchestrator.deploy_orchestrator = spy.deploy
    orchestrator.invoke_orchestrator = spy.invoke
    config.AWS.deploy_orchestrator = True
    try:
        return orchestrator.route(_request(), _caps())
    finally:
        orchestrator.deploy_orchestrator = real_deploy
        orchestrator.invoke_orchestrator = real_invoke
        config.AWS.deploy_orchestrator = deploy_flag


# --------------------------------------------------------------------------


def test_early_failure_carries_no_runtime_and_names_the_cause() -> None:
    """Nothing was created, so nothing may look like a runtime."""
    spy = _Spy(False, orchestrator.RuntimeHandle(), DEPLOY_REASON)
    result = _route_with(spy)

    check(not spy.invoked, "invoke is NOT called after a failed deploy")
    check(result.runtime is None,
          f"no runtime is carried (got {result.runtime!r})")
    check("no execution role resolved" in result.reason,
          f"the deploy's own reason survives ({result.reason[:70]!r})")
    check("deploy_orchestrator failed" in result.reason,
          "labelled as a deploy failure, so the failing step is named")
    check(result.route == "refund",
          f"and the local supervisor still answers the request ({result.route})")
    check(result.trace.synthetic is True,
          "the trace is marked synthetic, because no runtime produced it")


def test_late_failure_carries_the_billable_runtime() -> None:
    """create_agent_runtime succeeded; the READY poll did not. That runtime exists."""
    handle = orchestrator.RuntimeHandle(
        agent_runtime_id="rt-123",
        agent_runtime_arn="arn:aws:bedrock-agentcore:us-west-2:1:runtime/rt-123")
    spy = _Spy(False, handle, "runtime did not reach READY (status 'CREATE_FAILED'): quota")
    result = _route_with(spy)

    check(not spy.invoked, "invoke is still not called")
    check(result.runtime is not None and result.runtime.agent_runtime_arn == handle.agent_runtime_arn,
          "the handle IS carried, so notebook 99 can delete the runtime")
    check("CREATE_FAILED" in result.reason, f"with the failure as data ({result.reason[:60]!r})")
    check(result.route == "refund", "while the answer comes from the local supervisor")
    check(result.trace.synthetic is True,
          "and the trace says synthetic, so the notebook will not call this a hosted route")


def test_notebook_discriminators_separate_the_three_outcomes() -> None:
    """`has_runtime` and `hosted` are the two questions notebook 05 asks.

    They differ exactly in the late-failure case, which is the one that would otherwise
    either leak a runtime or claim a hosted route that never happened.
    """
    def discriminate(result):
        has_runtime = result.runtime is not None and bool(result.runtime.agent_runtime_arn)
        return has_runtime, has_runtime and not result.trace.synthetic

    early = _route_with(_Spy(False, orchestrator.RuntimeHandle(), DEPLOY_REASON))
    late = _route_with(_Spy(False, orchestrator.RuntimeHandle(
        agent_runtime_id="rt-1", agent_runtime_arn="arn:aws:x:::runtime/rt-1"), "poll failed"))
    good = _route_with(_Spy(True, orchestrator.RuntimeHandle(
        agent_runtime_id="rt-2", agent_runtime_arn="arn:aws:x:::runtime/rt-2"), ""))

    check(discriminate(early) == (False, False), "early failure: no teardown, not hosted")
    check(discriminate(late) == (True, False), "late failure: teardown YES, not hosted")
    check(discriminate(good) == (True, True), "success: teardown YES, hosted")


def test_successful_deploy_still_routes_through_the_runtime() -> None:
    """The fix must not break the path that works."""
    handle = orchestrator.RuntimeHandle(agent_runtime_id="rt-9",
                                        agent_runtime_arn="arn:aws:x:::runtime/rt-9")
    spy = _Spy(True, handle, "")
    result = _route_with(spy)

    check(spy.invoked, "invoke IS called when the deploy succeeded")
    check(result.route == "refund", f"the hosted route is used ({result.route})")
    check(result.runtime is handle, "the handle is carried for teardown")
    check(result.trace.synthetic is False, "and the trace is real, not synthetic")
    check(result.trace.xray_trace_id == "1-abc-def", "carrying the X-Ray trace id")


def test_reused_runtime_reports_reused() -> None:
    """A runtime pointed at by DEMO_ORCH_RUNTIME_ARN must never be torn down."""
    handle = orchestrator.RuntimeHandle(agent_runtime_arn="arn:aws:x:::runtime/pre-existing",
                                        reused=True)
    result = _route_with(_Spy(True, handle, "reused"))
    check(result.runtime is not None and result.runtime.reused is True,
          "reused survives onto the result, so 99 reports it and leaves it alone")


def main() -> int:
    print("test_orchestrator_deploy_failure: a failed deploy names its cause")
    try:
        test_early_failure_carries_no_runtime_and_names_the_cause()
        test_late_failure_carries_the_billable_runtime()
        test_notebook_discriminators_separate_the_three_outcomes()
        test_successful_deploy_still_routes_through_the_runtime()
        test_reused_runtime_reports_reused()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all orchestrator deploy-failure checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
