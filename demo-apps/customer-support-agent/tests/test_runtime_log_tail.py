"""Test: an invoke failure reports the runtime's own log, not just the API's message.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_runtime_log_tail

Three unrelated causes produced the identical API message in one session:

    RuntimeClientError: Runtime initialization time exceeded.
    Please make sure that initialization completes in 30s.

  1. the reinvent_demo package was missing from the deployment archive
  2. runtime_context.json was missing, so the agent's tools had no inputs
  3. importing config tried to mkdir under a read-only /var/task

Nothing was ever slow. Each one was fully explained in CloudWatch within seconds of the
deploy, and each cost a full kernel restart and notebook run to identify by guessing,
because the notebook printed only the API's message. The third was found by reading the
log; this module makes that automatic.

The property that matters: a log that cannot be read must say so. Returning "" would read
as "the agent logged nothing", which is a conclusion rather than an absence.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "local")
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="aim363-logtail-test-"))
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

# One event, shaped the way AgentCore actually delivers a traceback: the whole thing in a
# single message with embedded tabs instead of newlines. Taken from the real failure.
PACKED = (
    'Traceback (most recent call last):\t'
    '  File "/var/task/agent.py", line 48, in <module>\t'
    '    from reinvent_demo import apps, config\t'
    '  File "/var/task/reinvent_demo/config.py", line 80, in <module>\t'
    '    _d.mkdir(parents=True, exist_ok=True)\t'
    "PermissionError: [Errno 13] Permission denied: '/var/task/.demo_state'"
)


class _Logs:
    def __init__(self, streams=None, events=None, fail_on=""):
        self._streams = streams if streams is not None else [{"logStreamName": "s-1"}]
        self._events = events if events is not None else [{"message": PACKED}]
        self.fail_on = fail_on
        self.seen: dict = {}

    def describe_log_streams(self, **kw):
        self.seen["describe"] = kw
        if self.fail_on == "describe":
            raise RuntimeError("AccessDenied: logs:DescribeLogStreams")
        return {"logStreams": self._streams}

    def get_log_events(self, **kw):
        self.seen["get"] = kw
        if self.fail_on == "get":
            raise RuntimeError("AccessDenied: logs:GetLogEvents")
        return {"events": self._events}


def _with_logs(fake):
    real = config.aws_client

    def patched(service):
        if service == "logs":
            return fake
        return real(service)

    config.aws_client = patched
    return real


def _tail(fake, **kw) -> str:
    real = _with_logs(fake)
    try:
        return orchestrator._runtime_log_tail(RUNTIME_ID, "DEFAULT", **kw)
    finally:
        config.aws_client = real


# --------------------------------------------------------------------------


def test_log_group_name_matches_the_live_groups() -> None:
    """Checked against the groups AgentCore actually created for this runtime."""
    group = orchestrator._runtime_log_group(RUNTIME_ID, "DEFAULT")
    check(group == f"/aws/bedrock-agentcore/runtimes/{RUNTIME_ID}-DEFAULT",
          f"the group name is derived correctly ({group})")
    check(orchestrator._runtime_log_group(RUNTIME_ID, "") ==
          f"/aws/bedrock-agentcore/runtimes/{RUNTIME_ID}-DEFAULT",
          "an empty endpoint name falls back to the invoke qualifier")


def test_packed_traceback_is_split_into_lines() -> None:
    """AgentCore puts a whole traceback in one event, tab-separated."""
    out = _tail(_Logs())
    check("PermissionError: [Errno 13] Permission denied: '/var/task/.demo_state'" in out,
          "the exception line is present")
    check(out.count("\n") >= 5, f"and the traceback is split across lines ({out.count(chr(10))})")
    check("\t" not in out, "with no embedded tabs left")


def test_the_tail_is_the_end_not_the_beginning() -> None:
    """The exception is at the END of a traceback, so the tail is what matters."""
    many = [{"message": "\t".join(f"line-{i}" for i in range(1, 41))}]
    out = _tail(_Logs(events=many), lines=5)
    body = [line for line in out.splitlines() if not line.startswith("--- ")]
    check(body == ["line-36", "line-37", "line-38", "line-39", "line-40"],
          f"the last 5 lines are kept, in order ({body})")


def test_output_names_its_source() -> None:
    out = _tail(_Logs())
    check(f"--- /aws/bedrock-agentcore/runtimes/{RUNTIME_ID}-DEFAULT" in out,
          "the group is named, so the reader can go look themselves")
    check("--- stream s-1" in out, "and the stream")


def test_newest_stream_is_requested() -> None:
    fake = _Logs()
    _tail(fake)
    d = fake.seen["describe"]
    check(d.get("orderBy") == "LastEventTime" and d.get("descending") is True,
          "streams are ordered newest first")
    check(d.get("limit") == 1, "and only the newest is fetched")
    check(fake.seen["get"].get("startFromHead") is False,
          "events are read from the end of that stream")


def test_every_failure_mode_explains_itself() -> None:
    """An unreadable log must never come back as an empty string."""
    cases = [
        (_Logs(streams=[]), "no log streams yet", "a group with no streams"),
        (_Logs(events=[]), "is empty", "a stream with no events"),
        (_Logs(fail_on="describe"), "could not list streams", "no DescribeLogStreams"),
        (_Logs(fail_on="get"), "could not read", "no GetLogEvents"),
    ]
    for fake, needle, what in cases:
        out = _tail(fake)
        check(out != "", f"{what}: returns text rather than ''")
        check(needle in out, f"{what}: and says what happened ({out[:52]!r})")


def test_permission_hint_is_offered_when_streams_cannot_be_listed() -> None:
    """The execution role's log permissions were genuinely missing earlier in this work."""
    out = _tail(_Logs(fail_on="describe"))
    check("logs:DescribeLogStreams" in out, "the missing action is named")
    out2 = _tail(_Logs(streams=[]))
    check("permission to write there" in out2,
          "and an empty group suggests the write permission as a cause")


def test_invoke_appends_the_log_after_truncating_the_api_message() -> None:
    """A long AWS message must not squeeze the traceback out of the reason."""
    src = pathlib.Path("reinvent_demo/orchestrator.py").read_text()
    idx_trunc = src.find('f"invoke_agent_runtime failed: {type(exc).__name__}: {exc}"[:_REASON_LIMIT]')
    idx_tail = src.find("tail = _runtime_log_tail(handle.agent_runtime_id", idx_trunc)
    check(idx_trunc != -1, "the invoke failure path truncates the API message")
    check(idx_tail > idx_trunc,
          "and fetches the log tail AFTER that truncation, so the log survives")
    check('reason = f"{reason}\\n{tail}"' in src,
          "the log is appended on its own line")


def test_notebook_indents_a_multiline_reason() -> None:
    """A reason carrying a traceback must not wrap into the labels above it."""
    nb = pathlib.Path("nbsrc/05_aws_consumers_and_drift.py").read_text()
    check(nb.count("result.reason.splitlines()") >= 1 or
          nb.count('(result.reason or "(none recorded)").splitlines()') >= 1,
          "notebook 05 splits a multi-line reason")
    check(nb.count("for _line in _rest:") == 2,
          "and indents the continuation on both the hosted and fallback paths")


def main() -> int:
    print("test_runtime_log_tail: report the cause, not just the symptom")
    try:
        test_log_group_name_matches_the_live_groups()
        test_packed_traceback_is_split_into_lines()
        test_the_tail_is_the_end_not_the_beginning()
        test_output_names_its_source()
        test_newest_stream_is_requested()
        test_every_failure_mode_explains_itself()
        test_permission_hint_is_offered_when_streams_cannot_be_listed()
        test_invoke_appends_the_log_after_truncating_the_api_message()
        test_notebook_indents_a_multiline_reason()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all log-tail checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
