"""Test: the banner spells out which billable guards are ON and what each creates.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_banner_guards

The banner carried the cost guards as two quiet rows among nineteen:

    launch training    : True   run batch: True

so a run that launches a GPU fine-tune read the same as a run that creates nothing, and
settings supplied from demo_local.env were easy to believe "lost" because the notebook
SOURCE still shows the empty default. Both failure modes are about visibility of the
EFFECTIVE configuration, so the banner now names each guard that is on, what it creates,
and whether notebook 99 can delete it again.

Two of the five cannot be cleaned up by 99 (a submitted Bedrock batch job and a launched
SageMaker fine-tune). That belongs next to where they are switched on, not only in the
RUNBOOK.

Validates: Requirements 6.3, 7.1
"""

from __future__ import annotations

import os
import sys

os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import config  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0

_GUARD_ATTRS = [attr for _, attr, _, _ in config.BILLABLE_GUARDS]


def check(cond: bool, msg: str) -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  ok    {msg}")
    else:
        FAILURES.append(msg)
        print(f"  FAIL  {msg}")


class _Guards:
    """Set every billable guard to `value` for the duration of the block, then restore."""

    def __init__(self, **values):
        self.values = values

    def __enter__(self):
        self.saved = {a: getattr(config.AWS, a, False) for a in _GUARD_ATTRS}
        for attr in _GUARD_ATTRS:
            setattr(config.AWS, attr, self.values.get(attr, False))
        return self

    def __exit__(self, *exc):
        for attr, val in self.saved.items():
            setattr(config.AWS, attr, val)
        return False


def test_all_off_says_so_plainly() -> None:
    """The committed default: every guard off, nothing created."""
    with _Guards():
        text = config.billable_guard_summary()
    check("all OFF" in text, "an all-off run says so in one line")
    check("create" in text and "nothing" in text,
          "and states that the live cells create nothing")
    check("ON " not in text, "no guard is listed as ON")


def test_each_on_guard_is_named_with_what_it_creates() -> None:
    """Every guard that is on appears by env-var name, with the resource it creates."""
    with _Guards(**{a: True for a in _GUARD_ATTRS}):
        text = config.billable_guard_summary()

    for env_name, _, creates, _ in config.BILLABLE_GUARDS:
        check(env_name in text, f"{env_name} is named when it is on")
        check(creates in text, f"and says it creates {creates}")
    check(f"{len(_GUARD_ATTRS)} ON" in text,
          f"the count of enabled guards is stated ({len(_GUARD_ATTRS)} ON)")


def test_guards_99_cannot_clean_up_are_flagged() -> None:
    """The batch job and the fine-tune are marked as NOT torn down by notebook 99."""
    with _Guards(run_batch=True, launch_training=True):
        text = config.billable_guard_summary()
    check(text.count("NOT deleted by 99") == 2,
          "both guards 99 cannot clean up are flagged (got "
          f"{text.count('NOT deleted by 99')})")
    check("DEMO_RUN_BATCH" in text and "DEMO_LAUNCH_TRAINING" in text,
          "and both are named")
    check("DEMO_BUILD_KB" in text,
          "the guards that are off are still listed, so the full picture is visible")


def test_mixed_state_separates_on_from_off() -> None:
    """A partial run reports both halves without implying the off ones are on."""
    with _Guards(build_kb=True):
        text = config.billable_guard_summary()
    check("1 ON" in text, "exactly one guard is reported on")
    check("ON  DEMO_BUILD_KB" in text, "the enabled one is listed with its ON marker")
    check("ON  DEMO_LAUNCH_TRAINING" not in text,
          "a disabled guard is NOT listed as ON")


def test_banner_includes_the_summary_and_the_profile_in_aws_mode() -> None:
    """The aws banner carries the guard summary and the resolved profile.

    The profile matters because a wrong one silently resolved the caller's SSO role as the
    knowledge base role; seeing which profile is in play is the cheapest way to catch that.
    """
    saved_aws, saved_local = config.IS_AWS, config.IS_LOCAL
    saved_profile = config.AWS.profile
    config.IS_AWS, config.IS_LOCAL = True, False
    config.AWS.profile = "my-profile"
    try:
        with _Guards(launch_training=True):
            text = config.banner()
    finally:
        config.IS_AWS, config.IS_LOCAL = saved_aws, saved_local
        config.AWS.profile = saved_profile

    check("billable guards" in text, "the banner carries the guard summary in aws mode")
    check("DEMO_LAUNCH_TRAINING" in text, "and the enabled guard is visible in it")
    check("aws profile        : my-profile" in text, "the banner names the resolved profile")
    check("namespace          :" in text, "the namespace stays visible too")


def test_local_banner_makes_no_aws_claims() -> None:
    """Local mode prints no guard summary: there is nothing billable to report."""
    saved_aws, saved_local = config.IS_AWS, config.IS_LOCAL
    config.IS_AWS, config.IS_LOCAL = False, True
    try:
        text = config.banner()
    finally:
        config.IS_AWS, config.IS_LOCAL = saved_aws, saved_local
    check("billable guards" not in text,
          "no guard summary in local mode (no AWS call is made)")
    check("no AWS calls" in text, "local mode says it makes no AWS calls")


def main() -> int:
    print("test_banner_guards: effective billable configuration is visible, not buried")
    test_all_off_says_so_plainly()
    test_each_on_guard_is_named_with_what_it_creates()
    test_guards_99_cannot_clean_up_are_flagged()
    test_mixed_state_separates_on_from_off()
    test_banner_includes_the_summary_and_the_profile_in_aws_mode()
    test_local_banner_makes_no_aws_claims()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all banner guard-visibility checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
