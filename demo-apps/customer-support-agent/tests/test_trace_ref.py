"""Test: the trace reference on a successful hosted route is complete.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_trace_ref

From the first hosted route that actually worked:

    route            : refund
    runtime_session  : aim363-d3c8d877a2f44eac9a0c0f76826fec28
    xray_trace_id    :
    reason           : no traceId on the invoke response; xray_trace_id left empty

and the captured artifact's agent_runtime_arn was empty too. Two separate bugs hidden
behind a successful answer:

  * `agentRuntimeArn` is not a member of the InvokeAgentRuntime response. Reading it off
    the response left the arn empty on EVERY successful hosted route; it comes from the
    handle, which is where it is known.
  * The runtime populated `traceParent`, the W3C field, not the legacy `traceId`. The
    reason said no trace existed when one did.

Beat 5 cites the trace, so an empty id is a slide that cannot link to its own evidence.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "local")
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="aim363-trace-test-"))
os.environ["DEMO_STATE_DIR"] = str(_TMP)

from reinvent_demo import orchestrator  # noqa: E402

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


HANDLE = orchestrator.RuntimeHandle(
    agent_runtime_id="aim363_orchestrator-EXAMPLE123",
    agent_runtime_arn=("arn:aws:bedrock-agentcore:us-west-2:123456789012:runtime/"
                       "aim363_orchestrator-EXAMPLE123"),
    endpoint_name="DEFAULT")

SESSION = "aim363-d3c8d877a2f44eac9a0c0f76826fec28"


# --------------------------------------------------------------------------


def test_documented_w3c_conversion() -> None:
    """The exact example from the X-Ray developer guide."""
    got = orchestrator._xray_id_from_traceparent(
        "00-4efaaf4d1e8720b39541901950019ee5-00f067aa0ba902b7-01")
    check(got == "1-4efaaf4d-1e8720b39541901950019ee5",
          f"W3C 4efaaf4d... becomes 1-4efaaf4d-1e8720b39541901950019ee5 (got {got})")


def test_malformed_traceparent_yields_nothing() -> None:
    """A plausible-looking but wrong id would deep-link a slide to nothing."""
    for bad, what in (("", "empty"),
                      ("00-tooshort-abc-01", "a short trace-id"),
                      ("not-a-traceparent", "no hex field"),
                      ("00-" + "Z" * 32 + "-abc-01", "non-hex characters"),
                      ("00", "a truncated header")):
        check(orchestrator._xray_id_from_traceparent(bad) == "",
              f"{what} yields no id")


def test_arn_comes_from_the_handle_not_the_response() -> None:
    """agentRuntimeArn is not a member of the InvokeAgentRuntime response."""
    trace, _ = orchestrator._xray_trace_ref({"runtimeSessionId": SESSION}, HANDLE)
    check(trace.agent_runtime_arn == HANDLE.agent_runtime_arn,
          "the arn is taken from the handle")
    # Prove the response is not the source: a response claiming a different arn is ignored.
    trace2, _ = orchestrator._xray_trace_ref(
        {"runtimeSessionId": SESSION, "agentRuntimeArn": "arn:aws:WRONG"}, HANDLE)
    check(trace2.agent_runtime_arn == HANDLE.agent_runtime_arn,
          "and a response field of that name is not trusted over it")
    trace3, _ = orchestrator._xray_trace_ref({"runtimeSessionId": SESSION}, None)
    check(trace3.agent_runtime_arn == "", "with no handle, the arn is empty rather than wrong")


def test_native_trace_id_is_preferred() -> None:
    trace, reason = orchestrator._xray_trace_ref(
        {"runtimeSessionId": SESSION,
         "traceId": "1-58406520-a006649127e371903a2de979",
         "traceParent": "00-4efaaf4d1e8720b39541901950019ee5-00f067aa0ba902b7-01"}, HANDLE)
    check(trace.xray_trace_id == "1-58406520-a006649127e371903a2de979",
          "traceId wins when both are present")
    check(reason == "", f"and no reason is recorded ({reason!r})")


def test_traceparent_is_used_when_trace_id_is_absent() -> None:
    """The live case: the runtime populated traceParent only."""
    trace, reason = orchestrator._xray_trace_ref(
        {"runtimeSessionId": SESSION,
         "traceParent": "00-4efaaf4d1e8720b39541901950019ee5-00f067aa0ba902b7-01"}, HANDLE)
    check(trace.xray_trace_id == "1-4efaaf4d-1e8720b39541901950019ee5",
          f"the id is derived ({trace.xray_trace_id})")
    check("derived from the W3C traceParent" in reason,
          "and the reason names where it came from, so a slide can cite its source")
    check(trace.runtime_session_id == SESSION, "the session id is carried through")
    check(trace.synthetic is False, "and the trace is not marked synthetic")


def test_unusable_traceparent_says_so_without_inventing_an_id() -> None:
    trace, reason = orchestrator._xray_trace_ref(
        {"runtimeSessionId": SESSION, "traceParent": "garbage"}, HANDLE)
    check(trace.xray_trace_id == "", "no id is invented from an unusable traceParent")
    check("not a W3C trace context" in reason, f"and the reason says why ({reason[:60]!r})")
    check("answer unaffected" in reason,
          "while making clear the routed answer does not depend on it")


def test_neither_field_present() -> None:
    trace, reason = orchestrator._xray_trace_ref({"runtimeSessionId": SESSION}, HANDLE)
    check(trace.xray_trace_id == "", "no id when the response carries neither field")
    check("no traceId or traceParent" in reason,
          f"and the reason names both fields it looked for ({reason[:52]!r})")


def test_response_shape_matches_the_sdk() -> None:
    """Pin the fields this helper reads against the installed model, where readable."""
    try:
        import botocore.session
        model = botocore.session.get_session().get_service_model("bedrock-agentcore")
        members = set(model.operation_model("InvokeAgentRuntime").output_shape.members)
    except Exception as exc:  # noqa: BLE001  service absent from this SDK
        print(f"  skip  SDK model unreadable ({type(exc).__name__})")
        return
    for field in ("runtimeSessionId", "traceId", "traceParent"):
        check(field in members, f"the SDK models {field}, which this helper reads")
    check("agentRuntimeArn" not in members,
          "and does NOT model agentRuntimeArn, which is why the handle supplies it")


def main() -> int:
    print("test_trace_ref: a successful route must carry a usable trace reference")
    try:
        test_documented_w3c_conversion()
        test_malformed_traceparent_yields_nothing()
        test_arn_comes_from_the_handle_not_the_response()
        test_native_trace_id_is_preferred()
        test_traceparent_is_used_when_trace_id_is_absent()
        test_unusable_traceparent_says_so_without_inventing_an_id()
        test_neither_field_present()
        test_response_shape_matches_the_sdk()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all trace-reference checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
