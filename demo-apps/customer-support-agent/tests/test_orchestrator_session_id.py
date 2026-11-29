"""Test: the AgentCore runtime session id satisfies the API's length floor.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_orchestrator_session_id

The failure, from a live run that had finally got a runtime deployed:

    invoke_agent_runtime failed: ParamValidationError: Parameter validation failed:
    Invalid length for parameter runtimeSessionId, value: 32, valid min length: 33

`uuid.uuid4().hex` is 32 characters. The API wants 33. One short, and botocore rejects it
client-side, so a runtime that deployed fine was never actually asked anything.

Read off the SDK model, runtimeSessionId is min 33 / max 256 and carries idempotencyToken,
which means botocore would have invented an id had the parameter been omitted. It is
supplied explicitly anyway: the session id is what deep-links the CloudWatch GenAI
Observability view, and a slide cannot cite an id the SDK generated out of sight.

This module checks the generated id against the constraints read from the live SDK model
rather than against the numbers hardcoded above, so a future change to the floor is caught
here instead of in a live run.
"""

from __future__ import annotations

import os
import pathlib
import re
import shutil
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "local")
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="aim363-sid-test-"))
os.environ["DEMO_STATE_DIR"] = str(_TMP)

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


SOURCE = pathlib.Path("reinvent_demo/orchestrator.py").read_text()

# The documented floor, used only when the live SDK model cannot be read.
FALLBACK_MIN, FALLBACK_MAX = 33, 256


def _sdk_bounds() -> tuple[int, int, str]:
    """(min, max, source) for runtimeSessionId, preferring the installed SDK model."""
    try:
        import botocore.session
        model = botocore.session.get_session().get_service_model("bedrock-agentcore")
        shape = model.operation_model("InvokeAgentRuntime").input_shape
        meta = shape.members["runtimeSessionId"].metadata
        return int(meta["min"]), int(meta["max"]), "the installed SDK model"
    except Exception:  # noqa: BLE001  service absent from this SDK
        return FALLBACK_MIN, FALLBACK_MAX, "the documented values (SDK model unreadable)"


def _generated_ids(n: int = 200) -> list[str]:
    """Build ids the same way invoke_orchestrator does, from the literal in the source.

    Reading the format out of the source keeps this test honest: it cannot pass by
    agreeing with a copy of the expression that has since diverged.
    """
    import uuid

    m = re.search(r'session_id = f"([^"]*)\{uuid\.uuid4\(\)\.hex\}([^"]*)"', SOURCE)
    assert m, "could not find the session_id f-string in orchestrator.py"
    head, tail = m.group(1), m.group(2)
    return [f"{head}{uuid.uuid4().hex}{tail}" for _ in range(n)]


# --------------------------------------------------------------------------


def test_bare_uuid_hex_is_too_short() -> None:
    """Pin the defect, so nobody simplifies the expression back to it."""
    import uuid

    lo, _, src = _sdk_bounds()
    bare = uuid.uuid4().hex
    check(len(bare) == 32, f"uuid4().hex is {len(bare)} characters")
    check(len(bare) < lo,
          f"which is below the minimum of {lo} from {src}; that was the failure")
    check("runtimeSessionId=uuid.uuid4().hex" not in SOURCE.replace(" ", ""),
          "and the bare expression is no longer passed to invoke_agent_runtime")


def test_generated_ids_satisfy_the_sdk_bounds() -> None:
    lo, hi, src = _sdk_bounds()
    ids = _generated_ids()
    lengths = {len(x) for x in ids}
    check(all(lo <= len(x) <= hi for x in ids),
          f"every generated id is within [{lo}, {hi}] per {src} (lengths seen: {lengths})")
    check(len(lengths) == 1, f"and the length is constant ({lengths})")


def test_ids_are_unique_per_invoke() -> None:
    """A session id is per-invoke; reuse would merge separate traces."""
    ids = _generated_ids(500)
    check(len(set(ids)) == len(ids), f"{len(ids)} generated ids are all distinct")


def test_ids_carry_the_demo_prefix() -> None:
    """Findability: these sessions must be identifiable among others in the account."""
    ids = _generated_ids(5)
    check(all(x.startswith("aim363-") for x in ids),
          f"ids are prefixed for the demo ({ids[0]})")


def test_id_is_passed_explicitly_not_left_to_botocore() -> None:
    """runtimeSessionId is an idempotencyToken, so botocore would fill it in silently."""
    check("runtimeSessionId=session_id" in SOURCE,
          "the id is passed explicitly to invoke_agent_runtime")
    lo, hi, src = _sdk_bounds()
    try:
        import botocore.session
        model = botocore.session.get_session().get_service_model("bedrock-agentcore")
        meta = (model.operation_model("InvokeAgentRuntime")
                .input_shape.members["runtimeSessionId"].metadata)
        check(meta.get("idempotencyToken") is True,
              "the SDK marks it idempotencyToken, which is why omitting it would 'work'")
        check("runtimeSessionId" not in
              model.operation_model("InvokeAgentRuntime").input_shape.required_members,
              "and it is not a required member, so the explicit pass is a choice")
    except Exception as exc:  # noqa: BLE001
        print(f"  skip  SDK model unreadable ({type(exc).__name__})")


def main() -> int:
    print("test_orchestrator_session_id: 32 characters was one short")
    try:
        test_bare_uuid_hex_is_too_short()
        test_generated_ids_satisfy_the_sdk_bounds()
        test_ids_are_unique_per_invoke()
        test_ids_carry_the_demo_prefix()
        test_id_is_passed_explicitly_not_left_to_botocore()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all session-id checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
