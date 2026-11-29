#!/usr/bin/env python3
"""Local-mode no-AWS smoke test for the reinvent_demo.apps scaffold.

Credential-free and dependency-free, matching local_checks.py / test_config_apps.py.
Run with:

    ./.venv/bin/python -m tests.test_apps_scaffold

Property 9: Local mode makes no AWS call (at the module level).
Under DEMO_MODE=local, config.aws_session is patched to raise if called, then:
  * importing apps triggers no session creation (import is side-effect free / boto3-free);
  * constructing a BackendStatus and calling _guard_off_plan raise nothing and create no
    session;
  * the guard-off status is available=False with a non-empty plan and an empty handle.

Example/smoke test (a binary condition: an AWS call either happened or it did not), not
a property test that varies generated inputs.

Validates: Requirements 6.5, 6.6
"""

from __future__ import annotations

import os
import sys

# Local mode is the default, but set it explicitly so the test is self-contained.
os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import config  # noqa: E402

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


class _SessionCreated(Exception):
    """Raised by the patched aws_session so any AWS session creation is a hard failure."""


def _patch_session_to_raise():
    """Patch config.aws_session to raise; return the original for restore."""
    original = config.aws_session

    def _raise(*args, **kwargs):
        raise _SessionCreated("aws_session must not be called in local mode")

    config.aws_session = _raise  # type: ignore[assignment]
    return original


def test_import_and_helper_make_no_aws_call() -> None:
    """Import apps and exercise the scaffold with aws_session patched to raise."""
    original = _patch_session_to_raise()
    raised: Exception | None = None
    status = None
    try:
        # Import happens under the patch: a session created at import would raise here.
        from reinvent_demo import apps

        # Construct a BackendStatus directly (default plan/handle are independent dicts).
        direct = apps.BackendStatus(name="chat", available=True)
        check(direct.plan == {} and direct.handle == {},
              "BackendStatus defaults: empty plan and handle")

        # The shared guard-off helper: names the guard, carries the plan, creates nothing.
        plan = {"create_knowledge_base": True, "documents": 3}
        status = apps._guard_off_plan("chat", plan, "DEMO_BUILD_KB")
    except Exception as exc:  # noqa: BLE001 - capture so we can assert nothing raised
        raised = exc
    finally:
        config.aws_session = original  # type: ignore[assignment]

    check(not isinstance(raised, _SessionCreated),
          "no AWS session was created (aws_session never called)")
    check(raised is None, f"nothing raised while importing apps and calling the helper "
                          f"(got {type(raised).__name__ if raised else 'none'})")

    check(status is not None and status.available is False,
          "_guard_off_plan returns available=False")
    check(status is not None and bool(status.plan),
          "_guard_off_plan returns a non-empty plan")
    check(status is not None and status.handle == {},
          "_guard_off_plan returns an empty handle")
    check(status is not None and "DEMO_BUILD_KB" in status.reason,
          "_guard_off_plan reason names the guard env var that is off")


def main() -> int:
    print("test_apps_scaffold: reinvent_demo.apps local-mode no-AWS scaffold")
    test_import_and_helper_make_no_aws_call()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all apps scaffold checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
