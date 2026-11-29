#!/usr/bin/env python3
"""Property test: a provided endpoint name suppresses deployment (reuse path).

Credential-free and dependency-free, matching local_checks.py / test_kb_guard_planonly.py.
Run with:

    ./.venv/bin/python -m tests.test_triage_reuse

Property 2: Endpoint reuse suppresses deployment.
Over generated endpoint names and BOTH `deploy_triage` values, with
`config.AWS.qwen_endpoint_name` set, asserts:
  * setup_triage_endpoint returns available=True,
  * the handle references the provided endpoint name with reused=True,
  * NO deploy path is taken -- enforced by poisoning the SageMaker SDK import so any
    attempt to reach the ModelBuilder deploy branch raises.

The guard and endpoint name are forced on the module-level `config.AWS` singleton (the same
singleton setup_triage_endpoint reads), restored afterwards. No boto3/sagemaker/credentials
are used: the reuse path never imports the SDK, and the import guard proves it.

Validates: Requirements 2.2
"""

from __future__ import annotations

import builtins
import os
import random
import sys

os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import apps, config  # noqa: E402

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
    """Context manager that fails the test if any boto3/sagemaker import is attempted.

    The reuse path deploys nothing and must not import the SageMaker SDK, so reaching an
    import of `sagemaker` (or boto3/botocore) is a bug.
    """

    def __enter__(self):
        self._real = builtins.__import__

        def guard(name, *a, **k):
            if name.split(".")[0] in ("boto3", "botocore", "sagemaker"):
                raise AssertionError(f"reuse path attempted an SDK import: {name}")
            return self._real(name, *a, **k)

        builtins.__import__ = guard
        return self

    def __exit__(self, *exc):
        builtins.__import__ = self._real
        return False


def _gen_endpoint_name(rng: random.Random) -> str:
    return f"qwen3-triage-{rng.randint(1000, 999999)}"


def test_reuse_name_suppresses_deploy_for_both_guard_values() -> None:
    """With qwen_endpoint_name set, over generated names and both deploy_triage values,
    setup returns available=True, reused=True referencing the name, and imports no SDK."""
    rng = random.Random(20261203)
    saved_name = config.AWS.qwen_endpoint_name
    saved_guard = config.AWS.deploy_triage

    all_available = True
    all_reused = True
    all_name_ok = True
    no_sdk_import = True
    try:
        for _ in range(120):
            name = _gen_endpoint_name(rng)
            config.AWS.qwen_endpoint_name = name
            # Reuse must win REGARDLESS of the deploy guard, so vary it every iteration.
            config.AWS.deploy_triage = rng.choice([True, False])
            try:
                with _SdkImportGuard():
                    status = apps.setup_triage_endpoint()
            except AssertionError:
                no_sdk_import = False
                continue
            if status.available is not True:
                all_available = False
            if status.handle.get("reused") is not True:
                all_reused = False
            if status.handle.get("endpoint_name") != name:
                all_name_ok = False
    finally:
        config.AWS.qwen_endpoint_name = saved_name
        config.AWS.deploy_triage = saved_guard

    check(no_sdk_import, "reuse path imports no boto3/sagemaker SDK (deploys nothing)")
    check(all_available, "setup_triage_endpoint returns available=True on the reuse path")
    check(all_reused, "handle marks reused=True (endpoint was not created)")
    check(all_name_ok, "handle references the provided endpoint name")


def main() -> int:
    print("test_triage_reuse: a provided endpoint name suppresses deployment")
    test_reuse_name_suppresses_deploy_for_both_guard_values()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all triage reuse checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
