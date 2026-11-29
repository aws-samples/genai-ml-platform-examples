#!/usr/bin/env python3
"""Smoke test: config.resolve_execution_role auto-detects the SageMaker execution role.

Credential-free and dependency-free, matching local_checks.py / test_triage_fallback.py.
Run with:

    ./.venv/bin/python -m tests.test_execution_role

resolve_execution_role lets the notebook-05 real backends work WITHOUT the user pasting
DEMO_SM_EXEC_ROLE: inside SMUS the role comes from the SageMaker session. This test pins
the precedence and the never-hit-AWS-twice cache without any real AWS:

  (a) env override wins, and NO SDK import happens (the sagemaker/boto3 import is poisoned
      to prove the override short-circuits before any AWS call);
  (b) with the env empty, a patched sagemaker Session().get_caller_identity_arn() value is
      returned;
  (c) when the SDK and STS both fail/raise, "" is returned (never an exception);
  (d) caching: a second call does not re-invoke the resolver (the SDK is called once).

All seams (config.AWS.sm_execution_role_arn, the `sagemaker` module, config.aws_session)
are faked, so no boto3/sagemaker/credentials are used.

Validates: Requirements 2.1, 2.5
"""

from __future__ import annotations

import builtins
import os
import sys
import types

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


class _SdkImportGuard:
    """Fails the test if any boto3/sagemaker import is attempted.

    Used on the env-override path, which must return before touching the SDK.
    """

    def __enter__(self):
        self._real = builtins.__import__

        def guard(name, *a, **k):
            if name.split(".")[0] in ("boto3", "botocore", "sagemaker"):
                raise AssertionError(f"resolve touched an SDK import: {name}")
            return self._real(name, *a, **k)

        builtins.__import__ = guard
        return self

    def __exit__(self, *exc):
        builtins.__import__ = self._real
        return False


class _FakeSagemakerModule:
    """A stand-in `sagemaker` module exposing session.Session().get_caller_identity_arn().

    Installed into sys.modules so the lazy `import sagemaker` inside resolve_execution_role
    picks it up. Counts how many times the SDK is asked, to prove the cache.
    """

    def __init__(self, arn: str):
        self._arn = arn
        self.calls = 0
        module = self  # closure target

        class _Session:
            def get_caller_identity_arn(self_inner):
                module.calls += 1
                return module._arn

        session_ns = types.SimpleNamespace(Session=_Session)
        self.session = session_ns

    def install(self, name: str = "sagemaker"):
        self._name = name
        self._saved = sys.modules.get(name)
        sys.modules[name] = self  # type: ignore[assignment]

    def uninstall(self):
        if self._saved is not None:
            sys.modules[self._name] = self._saved
        else:
            sys.modules.pop(self._name, None)


def _reset_cache() -> None:
    config._EXECUTION_ROLE = None  # type: ignore[attr-defined]


def test_env_override_wins_without_touching_the_sdk() -> None:
    """When AWS.sm_execution_role_arn is set, it is returned and no SDK import happens."""
    saved_role = config.AWS.sm_execution_role_arn
    override = "arn:aws:iam::123456789012:role/DemoExplicitRole"
    config.AWS.sm_execution_role_arn = override
    _reset_cache()
    try:
        with _SdkImportGuard():
            got = config.resolve_execution_role()
    except AssertionError as exc:
        got = None
        check(False, f"env override must not import an SDK ({exc})")
    finally:
        config.AWS.sm_execution_role_arn = saved_role
        _reset_cache()

    check(got == override, "env override is returned verbatim (explicit ARN wins)")


def test_sagemaker_session_arn_is_returned_when_env_empty() -> None:
    """With the env empty, the SageMaker session's caller-identity ARN is returned."""
    saved_role = config.AWS.sm_execution_role_arn
    config.AWS.sm_execution_role_arn = ""
    sm_arn = "arn:aws:iam::123456789012:role/service-role/AmazonSageMaker-ExecutionRole"
    fake = _FakeSagemakerModule(sm_arn)
    fake.install()
    _reset_cache()
    try:
        got = config.resolve_execution_role()
    finally:
        fake.uninstall()
        config.AWS.sm_execution_role_arn = saved_role
        _reset_cache()

    check(got == sm_arn, "the SageMaker session execution-role ARN is returned")
    check(fake.calls == 1, "the SageMaker SDK was consulted exactly once")


def test_all_paths_failing_returns_empty_string_never_raises() -> None:
    """When the SDK import fails AND STS raises, resolve returns "" (no exception)."""
    saved_role = config.AWS.sm_execution_role_arn
    saved_session = config.aws_session
    config.AWS.sm_execution_role_arn = ""

    # Ensure no real `sagemaker` module can satisfy the lazy import: shadow it with one
    # that raises on the attribute access resolve uses.
    class _BrokenSagemaker:
        @property
        def session(self):
            raise RuntimeError("no sagemaker session available")

    broken = _BrokenSagemaker()
    saved_sm = sys.modules.get("sagemaker")
    sys.modules["sagemaker"] = broken  # type: ignore[assignment]

    class _BrokenSession:
        def client(self, service):
            raise RuntimeError("no credentials")

    config.aws_session = lambda refresh=False: _BrokenSession()  # type: ignore[assignment]
    _reset_cache()
    raised = False
    got = None
    try:
        got = config.resolve_execution_role()
    except Exception as exc:  # noqa: BLE001  the whole point is that it must not raise
        raised = True
        print(f"  FAIL  resolve raised {type(exc).__name__}: {exc}")
    finally:
        if saved_sm is not None:
            sys.modules["sagemaker"] = saved_sm
        else:
            sys.modules.pop("sagemaker", None)
        config.aws_session = saved_session  # type: ignore[assignment]
        config.AWS.sm_execution_role_arn = saved_role
        _reset_cache()

    check(not raised, "resolve never raises even when SDK and STS both fail")
    check(got == "", "resolve returns \"\" when nothing resolves")


def test_second_call_uses_the_cache_and_does_not_reinvoke() -> None:
    """A second resolve does not re-consult the SDK (the resolved value is cached)."""
    saved_role = config.AWS.sm_execution_role_arn
    config.AWS.sm_execution_role_arn = ""
    sm_arn = "arn:aws:iam::123456789012:role/CachedRole"
    fake = _FakeSagemakerModule(sm_arn)
    fake.install()
    _reset_cache()
    try:
        first = config.resolve_execution_role()
        second = config.resolve_execution_role()
    finally:
        fake.uninstall()
        config.AWS.sm_execution_role_arn = saved_role
        _reset_cache()

    check(first == sm_arn and second == sm_arn, "both calls return the same resolved ARN")
    check(fake.calls == 1, "the second call is served from cache (SDK consulted only once)")


def test_assumed_role_arn_is_converted_to_an_iam_role_arn() -> None:
    """STS fallback: a simple assumed-role ARN is converted to its IAM role ARN."""
    arn = "arn:aws:sts::123456789012:assumed-role/MyExecRole/session-abc123"
    converted = config._assumed_role_to_iam_role(arn)  # type: ignore[attr-defined]
    check(converted == "arn:aws:iam::123456789012:role/MyExecRole",
          "assumed-role ARN converts to arn:aws:iam::<acct>:role/<name>")

    plain = "arn:aws:iam::123456789012:role/AlreadyARole"
    check(config._assumed_role_to_iam_role(plain) == plain,  # type: ignore[attr-defined]
          "a non-assumed-role ARN is returned unchanged")


def main() -> int:
    print("test_execution_role: config.resolve_execution_role precedence + cache")
    test_env_override_wins_without_touching_the_sdk()
    test_sagemaker_session_arn_is_returned_when_env_empty()
    test_all_paths_failing_returns_empty_string_never_raises()
    test_second_call_uses_the_cache_and_does_not_reinvoke()
    test_assumed_role_arn_is_converted_to_an_iam_role_arn()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all execution-role resolution checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
