#!/usr/bin/env python3
"""Property test: the triage cost guard defaults off and plan-only creates nothing.

Credential-free and dependency-free, matching local_checks.py / test_kb_guard_planonly.py.
Run with:

    ./.venv/bin/python -m tests.test_triage_guard_planonly

Property 1: Cost guards default off and plan-only creates nothing.
With the Triage_App cost guard (deploy_triage) OFF and no reused endpoint name, over many
seeded iterations, asserts:
  * setup_triage_endpoint returns available=False,
  * the plan is non-empty and names JumpStartModel / deploy plus the model id, version, and
    instance,
  * the resource handle is empty (nothing created/deployed),
  * NO deploy is attempted -- enforced by poisoning the SageMaker SDK import so reaching the
    guard-on deploy branch raises.

The guard is forced off and the endpoint name cleared on the module-level `config.AWS`
singleton (the same singleton setup_triage_endpoint reads), restored afterwards. No
boto3/sagemaker/credentials are used; the guard-off path never imports the SDK.

Validates: Requirements 2.4, 6.1, 6.2
"""

from __future__ import annotations

import builtins
import os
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
    """Fails the test if any boto3/sagemaker import is attempted on the guard-off path."""

    def __enter__(self):
        self._real = builtins.__import__

        def guard(name, *a, **k):
            if name.split(".")[0] in ("boto3", "botocore", "sagemaker"):
                raise AssertionError(f"guard-off path attempted an SDK import: {name}")
            return self._real(name, *a, **k)

        builtins.__import__ = guard
        return self

    def __exit__(self, *exc):
        builtins.__import__ = self._real
        return False


def test_guard_off_is_plan_only_and_deploys_nothing() -> None:
    """With deploy_triage off and no endpoint name: available=False, non-empty plan naming
    the JumpStartModel deploy calls + model id/version/instance, empty handle, no deploy."""
    saved_guard = config.AWS.deploy_triage
    saved_name = config.AWS.qwen_endpoint_name
    config.AWS.deploy_triage = False
    config.AWS.qwen_endpoint_name = ""  # ensure the reuse path does not pre-empt the guard

    all_unavailable = True
    all_plan_nonempty = True
    all_handle_empty = True
    all_plan_named_calls = True
    all_ids_present = True
    no_deploy = True
    try:
        for _ in range(160):
            try:
                with _SdkImportGuard():
                    status = apps.setup_triage_endpoint()
            except AssertionError:
                no_deploy = False
                continue
            if status.available is not False:
                all_unavailable = False
            if not status.plan:
                all_plan_nonempty = False
            if status.handle != {}:
                all_handle_empty = False
            calls = " ".join(status.plan.get("calls", []))
            if not ("JumpStartModel" in calls
                    and "deploy" in calls
                    and "accept_eula" in calls):
                all_plan_named_calls = False
            if not (status.plan.get("model_id") == config.AWS.qwen_model_id
                    and status.plan.get("model_version") == config.AWS.qwen_model_version
                    and status.plan.get("instance_type") == config.AWS.qwen_instance):
                all_ids_present = False
    finally:
        config.AWS.deploy_triage = saved_guard
        config.AWS.qwen_endpoint_name = saved_name

    check(no_deploy, "guard-off path attempts no deploy (imports no SageMaker SDK)")
    check(all_unavailable, "setup_triage_endpoint returns available=False when guard is off")
    check(all_plan_nonempty, "guard-off status carries a non-empty plan")
    check(all_handle_empty, "guard-off status carries an empty handle (deployed nothing)")
    check(all_plan_named_calls,
          "plan names JumpStartModel + deploy(accept_eula=True)")
    check(all_ids_present, "plan names the model id, version, and instance")


def main() -> int:
    print("test_triage_guard_planonly: triage cost guard off is plan-only, deploys nothing")
    test_guard_off_is_plan_only_and_deploys_nothing()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all triage guard plan-only checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
