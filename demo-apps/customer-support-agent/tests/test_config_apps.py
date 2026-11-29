#!/usr/bin/env python3
"""Smoke test for the notebook-05 app config flags and identifiers on AwsConfig.

Credential-free and dependency-free, matching local_checks.py. Run with:

    ./.venv/bin/python -m tests.test_config_apps

Asserts:
  * build_kb and deploy_triage default OFF (an accidental run stays plan-only).
  * The Qwen defaults match the design: huggingface-reasoning-qwen3-4b-instruct-2507 / "*" / ml.g4dn.12xlarge.
  * kb_name and qwen_endpoint_name defaults.
  * An env override flips a guard and changes a default id (a fresh AwsConfig() reads
    os.environ at construction via the _flag/_env field factories).

Validates: Requirements 6.1, 2.2
"""

from __future__ import annotations

import os
import sys

# No AWS at import; local mode is the default but set it explicitly for safety.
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


def test_guard_defaults_off() -> None:
    """build_kb and deploy_triage default to True.

    Owner decision: notebook 05 creates its billable backends on a default run. This
    intentionally overrides the "cost guards default off" convention (unlike
    launch_training/run_batch, which stay off). Setting the env var to 0 must still turn
    a guard off -- verified in test_env_override_flips_guard_and_id.
    """
    aws = config.AwsConfig()
    check(aws.build_kb is True, "build_kb defaults to True (owner override)")
    check(aws.deploy_triage is True, "deploy_triage defaults to True (owner override)")


def test_qwen_and_kb_defaults() -> None:
    """The Qwen and KB identifier defaults match the design."""
    aws = config.AwsConfig()
    check(aws.qwen_model_id == "huggingface-reasoning-qwen3-4b-instruct-2507",
          "qwen_model_id defaults to huggingface-reasoning-qwen3-4b-instruct-2507")
    check(aws.qwen_model_version == "*", 'qwen_model_version defaults to "*"')
    check(aws.qwen_instance == "ml.g4dn.12xlarge",
          "qwen_instance defaults to ml.g4dn.12xlarge")
    check(aws.qwen_endpoint_name == "", "qwen_endpoint_name defaults to empty")
    check(aws.kb_name == "aim363-anycompany-products",
          "kb_name defaults to aim363-anycompany-products")


def test_env_override_flips_guard_and_id() -> None:
    """An env override turns a guard off and changes the instance on a fresh AwsConfig().

    The module-level config.AWS is unchanged (it was built at import); a freshly
    constructed AwsConfig reads the environment at construction time.
    """
    saved = {k: os.environ.get(k) for k in ("DEMO_DEPLOY_TRIAGE", "DEMO_QWEN_INSTANCE")}
    try:
        # The guard defaults ON, so prove the env var can turn it OFF (the safety escape).
        os.environ["DEMO_DEPLOY_TRIAGE"] = "0"
        # Use an instance distinct from the default so this tests override, not the default.
        os.environ["DEMO_QWEN_INSTANCE"] = "ml.g5.4xlarge"
        overridden = config.AwsConfig()
        check(overridden.deploy_triage is False,
              "DEMO_DEPLOY_TRIAGE=0 turns the deploy_triage guard off")
        check(overridden.qwen_instance == "ml.g5.4xlarge",
              "DEMO_QWEN_INSTANCE override changes the instance")
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def main() -> int:
    print("test_config_apps: notebook-05 app config flags")
    test_guard_defaults_off()
    test_qwen_and_kb_defaults()
    test_env_override_flips_guard_and_id()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all config app checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
