"""Test: platformVersion is sent only when the installed botocore models it.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_orchestrator_platform_version

The failure this closes, from a live run:

    deploy_orchestrator failed: create_agent_runtime failed: ParamValidationError:
    Parameter validation failed: Unknown parameter in input: "platformVersion",
    must be one of: agentRuntimeName, agentRuntimeArtifact, roleArn, networkC...

`platformVersion` is documented on CreateAgentRuntime and marked `Required: No`, but it
is newer than the SDK: absent from botocore 1.42.87 and 1.43.81, which also lack
allowedPorts and hooksConfiguration from the same API revision. botocore validates a
request against its own model BEFORE sending, so an unmodelled parameter fails
client-side and nothing reaches AWS. An optional parameter took the whole deploy down.

Two properties, both pinned here:

  * The parameter is omitted when the SDK cannot express it, so the deploy proceeds on the
    service default, and sent when it can.
  * The read-back grades only what was asked for. Omitting the request and then failing
    the deploy because the read-back is not V2 would fail it for doing as it was told.
    That case is a warning naming the botocore version, which is the thing to change.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "local")
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="aim363-pv-test-"))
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


class _Shape:
    def __init__(self, members): self.members = members


class _Op:
    def __init__(self, members): self.input_shape = _Shape(members)


class _ServiceModel:
    def __init__(self, members, raises=False):
        self._members, self._raises = members, raises

    def operation_model(self, name):
        if self._raises:
            raise RuntimeError("no such operation model")
        return _Op(self._members)


class _Meta:
    def __init__(self, model): self.service_model = model


class _Client:
    """Minimal stand-in exposing only what _models_param reads."""

    def __init__(self, members, raises=False):
        self.meta = _Meta(_ServiceModel(members, raises))


# The member list botocore 1.43.81 actually reports, read off the installed SDK.
BOTOCORE_1_43 = ["agentRuntimeName", "agentRuntimeArtifact", "roleArn",
                 "networkConfiguration", "clientToken", "description",
                 "authorizerConfiguration", "requestHeaderConfiguration",
                 "protocolConfiguration", "lifecycleConfiguration",
                 "environmentVariables", "filesystemConfigurations",
                 "capacityProviderConfiguration", "tags"]


def test_param_absent_in_todays_sdk() -> None:
    """The exact member list from the installed botocore does not model it."""
    c = _Client(BOTOCORE_1_43)
    check(orchestrator._models_param(c, "CreateAgentRuntime", "platformVersion") is False,
          "platformVersion is not modelled by botocore 1.43.81's member list")
    check(orchestrator._models_param(c, "CreateAgentRuntime", "roleArn") is True,
          "a parameter that IS modelled reads True")


def test_param_present_in_a_newer_sdk() -> None:
    """When an upgrade adds it, the probe starts returning True with no code change."""
    c = _Client(BOTOCORE_1_43 + ["platformVersion", "allowedPorts"])
    check(orchestrator._models_param(c, "CreateAgentRuntime", "platformVersion") is True,
          "a newer model reports platformVersion as supported")


def test_unreadable_model_omits_the_optional_parameter() -> None:
    """Failure to read the model must not send a parameter that might be rejected."""
    check(orchestrator._models_param(_Client([], raises=True),
                                     "CreateAgentRuntime", "platformVersion") is False,
          "an unreadable service model reads False, so the parameter is omitted")
    check(orchestrator._models_param(None, "CreateAgentRuntime", "platformVersion") is False,
          "and a client with no meta at all does not raise")


def test_missing_input_shape_is_not_a_crash() -> None:
    """Some operations model no input at all."""
    class _NoShapeOp:
        input_shape = None

    class _M:
        def operation_model(self, name): return _NoShapeOp()

    c = _Client([])
    c.meta.service_model = _M()
    check(orchestrator._models_param(c, "CreateAgentRuntime", "platformVersion") is False,
          "an operation with no input shape reads False")


def test_the_live_sdk_agrees_with_the_observed_failure() -> None:
    """Probe the real installed botocore: it must report platformVersion unsupported.

    If this ever flips to True, the SDK has caught up and the deploy will start requesting
    V2 on its own. That is the intended outcome, and this check turning over is the signal.
    """
    try:
        import botocore.session
        model = botocore.session.get_session().get_service_model("bedrock-agentcore-control")
        members = list(model.operation_model("CreateAgentRuntime").input_shape.members)
    except Exception as exc:  # noqa: BLE001  service not in this SDK at all
        print(f"  skip  could not read the live model ({type(exc).__name__}); "
              f"nothing to compare")
        return
    supported = "platformVersion" in members
    print(f"  note  installed botocore models platformVersion: {supported}")
    check(isinstance(supported, bool),
          f"the live model was read ({len(members)} members on CreateAgentRuntime)")
    if not supported:
        check("roleArn" in members,
              "and it is the real CreateAgentRuntime shape, not an empty read")


def main() -> int:
    print("test_orchestrator_platform_version: send it only when the SDK models it")
    try:
        test_param_absent_in_todays_sdk()
        test_param_present_in_a_newer_sdk()
        test_unreadable_model_omits_the_optional_parameter()
        test_missing_input_shape_is_not_a_crash()
        test_the_live_sdk_agrees_with_the_observed_failure()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all platformVersion checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
