"""Test: reuse must not serve code from an older checkout.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_runtime_staleness

Reuse was added to fix a ConflictException, and it introduced a worse failure. The commit
that put `reinvent_demo` into the deployment archive could not reach a runtime that
already existed, so reuse kept serving the build whose import crashed, and the same

    RuntimeClientError: Runtime initialization time exceeded.

came back with the fix already committed. A reuse path that cannot tell new code from old
turns every later fix into a silent no-op.

The runtime now carries a fingerprint of the source it was built from, in an environment
variable that GetAgentRuntime reads back. It lives on the RUNTIME, not in the receipt,
because the receipt has already been lost once.

Three outcomes, and all three matter:
  fingerprint matches  -> reuse, and skip the one-minute build entirely
  differs or absent    -> update_agent_runtime in place, keeping the arn the receipt holds
  unreadable           -> treat as stale, because guessing "fresh" serves stale code
"""

from __future__ import annotations

import os
import pathlib
import shutil
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "local")
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="aim363-stale-test-"))
os.environ["DEMO_STATE_DIR"] = str(_TMP)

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


RUNTIME_ID = "aim363_orchestrator-EXAMPLE123"
RUNTIME_ARN = f"arn:aws:bedrock-agentcore:us-west-2:1:runtime/{RUNTIME_ID}"


class _Control:
    """Stands in for the bedrock-agentcore-control client."""

    def __init__(self, status="READY", env=None, get_raises=False, name=None):
        self.status, self.env, self.get_raises = status, env or {}, get_raises
        self.name = name if name is not None else config.AWS.orchestrator_runtime_name

    def get_paginator(self, _op):
        outer = self

        class _P:
            def paginate(self, **_kw):
                return [{"agentRuntimes": [{
                    "agentRuntimeName": outer.name,
                    "agentRuntimeId": RUNTIME_ID,
                    "agentRuntimeArn": RUNTIME_ARN,
                    "status": outer.status,
                }]}]

        return _P()

    def get_agent_runtime(self, agentRuntimeId):  # noqa: N803  boto3 kwarg casing
        if self.get_raises:
            raise RuntimeError("AccessDenied: GetAgentRuntime")
        return {"status": self.status, "roleArn": "arn:aws:iam::1:role/r",
                "environmentVariables": self.env}


def _record(arn: str) -> None:
    config.apps_state_path().write_text(
        '{"orchestration": {"agent_runtime_arn": "%s", "reused": false}}' % arn)


# --------------------------------------------------------------------------


def test_digest_is_deterministic_and_content_sensitive() -> None:
    d1 = orchestrator._source_digest()
    d2 = orchestrator._source_digest()
    check(d1 == d2, f"the digest is stable across calls ({d1[:12]})")
    check(len(d1) == 64, "it is a full sha256 hex digest")

    # Touch a packaged source file and the digest must move.
    target = pathlib.Path("reinvent_demo/demo_feed.py")
    original = target.read_bytes()
    try:
        target.write_bytes(original + b"\n# staleness probe\n")
        d3 = orchestrator._source_digest()
    finally:
        target.write_bytes(original)
    check(d3 != d1, "editing one packaged module changes the digest")
    check(orchestrator._source_digest() == d1, "and restoring the file restores it")


def test_matching_fingerprint_reuses_without_building() -> None:
    _record(RUNTIME_ARN)
    digest = orchestrator._source_digest()
    control = _Control(env={orchestrator._DIGEST_ENV: digest})
    handle, reason, stale = orchestrator._discover_agent_runtime(control, config.AWS)
    check(handle is not None, "the runtime is found")
    check(stale is False, "and is NOT stale when the fingerprint matches")
    check("Built and uploaded nothing" in reason,
          "the reason says no build happened, which is the point of the check")
    check(handle.reused is False,
          "receipt match means reused=False, so notebook 99 still deletes it")


def test_absent_fingerprint_is_stale() -> None:
    """The live runtime's actual state: deployed before fingerprints existed."""
    _record(RUNTIME_ARN)
    control = _Control(env={})
    handle, reason, stale = orchestrator._discover_agent_runtime(control, config.AWS)
    check(stale is True, "a runtime with no fingerprint is stale")
    check("absent" in reason, f"and the reason says so ({reason[:60]!r})")
    check(handle is not None and handle.agent_runtime_id == RUNTIME_ID,
          "the handle is still returned, so the update targets the existing runtime")


def test_different_fingerprint_is_stale() -> None:
    _record(RUNTIME_ARN)
    control = _Control(env={orchestrator._DIGEST_ENV: "0" * 64})
    _, reason, stale = orchestrator._discover_agent_runtime(control, config.AWS)
    check(stale is True, "a different fingerprint is stale")
    check("DIFFERENT code" in reason and "updating it in place" in reason,
          "the reason names the mismatch and what will happen")


def test_unreadable_fingerprint_is_treated_as_stale() -> None:
    """Guessing 'fresh' would serve stale code; guessing 'stale' costs one update."""
    _record(RUNTIME_ARN)
    control = _Control(get_raises=True)
    handle, reason, stale = orchestrator._discover_agent_runtime(control, config.AWS)
    check(stale is True, "an unreadable fingerprint is treated as stale")
    check("could not read" in reason, f"with the reason as data ({reason[:60]!r})")
    check(handle is not None, "and the handle is still carried for the update")


def test_not_ready_blocks_instead_of_reusing_or_creating() -> None:
    _record(RUNTIME_ARN)
    control = _Control(status="CREATE_FAILED")
    handle, reason, stale = orchestrator._discover_agent_runtime(control, config.AWS)
    check(handle is None, "a failed runtime is not handed back for reuse")
    check(stale is False, "and is not reported as merely stale")
    check(reason.startswith("BLOCKED"),
          "the reason is BLOCKED, so the caller does not attempt a create")
    check("CREATE_FAILED" in reason and "delete-agent-runtime" in reason,
          "naming the status and the command that clears it")


def test_unknown_name_means_create() -> None:
    _record(RUNTIME_ARN)
    control = _Control(name="somebody-elses-agent")
    handle, reason, stale = orchestrator._discover_agent_runtime(control, config.AWS)
    check(handle is None and stale is False, "no match: nothing to reuse or update")
    check("deploying one" in reason, f"and the reason says a create follows ({reason!r})")


def test_unrecorded_runtime_is_not_ours_to_delete() -> None:
    """A bare name match may be another person's: the name is not namespaced."""
    _record("arn:aws:bedrock-agentcore:us-west-2:1:runtime/someone-else")
    digest = orchestrator._source_digest()
    control = _Control(env={orchestrator._DIGEST_ENV: digest})
    handle, reason, _ = orchestrator._discover_agent_runtime(control, config.AWS)
    check(handle is not None and handle.reused is True,
          "reused=True when our receipt names a different arn")
    check("teardown will leave it alone" in reason, "and the reason says teardown skips it")


def test_create_and_update_share_one_configuration() -> None:
    """Update used to send only what the SDK marks required, and the service refused it:

        ValidationException: NetworkConfiguration is required

    UpdateAgentRuntime's required-members list is narrower than what the service enforces,
    so "what the SDK says is required" is not a safe basis for an update. Both calls now
    build from one runtime_config dict, which also means an update cannot silently reset a
    setting the create had made.
    """
    src = pathlib.Path("reinvent_demo/orchestrator.py").read_text()
    check("runtime_config: dict = {" in src, "there is a single runtime configuration dict")
    check("**runtime_config}" in src, "create builds from it")
    check("for key, value in runtime_config.items():" in src, "and update builds from it")
    check("control.update_agent_runtime(**update_kwargs)" in src,
          "update passes the assembled kwargs rather than a hand-listed subset")
    check('"networkConfiguration"' in src.split("runtime_config: dict = {")[1][:400],
          "networkConfiguration is in the shared config, so update sends it")
    check('_models_param(control, "UpdateAgentRuntime", key)' in src,
          "and the update kwargs are filtered to what this SDK models")
    check('"environmentVariables": env_vars' in src,
          "the fingerprint travels with both calls")


def main() -> int:
    print("test_runtime_staleness: reuse must not serve an older checkout")
    try:
        test_digest_is_deterministic_and_content_sensitive()
        test_matching_fingerprint_reuses_without_building()
        test_absent_fingerprint_is_stale()
        test_different_fingerprint_is_stale()
        test_unreadable_fingerprint_is_treated_as_stale()
        test_not_ready_blocks_instead_of_reusing_or_creating()
        test_unknown_name_means_create()
        test_unrecorded_runtime_is_not_ours_to_delete()
        test_create_and_update_share_one_configuration()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all staleness checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
