"""Test: demo_local.env is parsed, applied with the right precedence, and kept narrow.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_localenv

The file exists so a real run's settings (account ids, role ARNs, a namespace, cost guards
switched on) live somewhere that is neither committed nor destroyed by
build_notebooks.py. Three properties have to hold:

  1. PRECEDENCE. The real environment beats the file, and the file beats the notebook's
     setdefault defaults. Applying with setdefault gives both halves at once.
  2. NARROWNESS. Only DEMO_* / AWS_* keys are read. A settings file is data, not a licence
     to set PATH, PYTHONPATH or LD_PRELOAD and change what the kernel executes.
  3. PROBLEMS ARE DATA. A malformed or out-of-scope line is reported, not raised (it must
     not crash a setup cell) and not silently dropped (a typo'd key that quietly does
     nothing is how a run ends up pointed at the wrong account).

Validates: Requirements 6.3
"""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import localenv  # noqa: E402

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


def test_parse_shapes() -> None:
    """Comments, blanks, `export `, quotes, and `=` inside a value."""
    settings, problems = localenv.parse(
        "\n".join([
            "# a comment",
            "",
            "DEMO_NAMESPACE=rv",
            "export DEMO_AWS_PROFILE=my-profile",
            'DEMO_KB_ROLE_ARN="arn:aws:iam::123456789012:role/r"',
            "  DEMO_SEED = 20261203  ",
            "AWS_REGION=us-west-2",
        ]))
    check(settings.get("DEMO_NAMESPACE") == "rv", "plain KEY=VALUE")
    check(settings.get("DEMO_AWS_PROFILE") == "my-profile", "a leading 'export ' is accepted")
    check(settings.get("DEMO_KB_ROLE_ARN") == "arn:aws:iam::123456789012:role/r",
          "surrounding quotes are stripped")
    check(settings.get("DEMO_SEED") == "20261203", "whitespace around key and value is trimmed")
    check(settings.get("AWS_REGION") == "us-west-2", "AWS_* keys are read too")
    check(problems == [], f"no problems reported for a clean file (got {problems})")


def test_narrow_key_allowlist() -> None:
    """Keys outside DEMO_* / AWS_* are reported and NOT applied."""
    settings, problems = localenv.parse(
        "PATH=/tmp/evil\nPYTHONPATH=/tmp/evil\nLD_PRELOAD=/tmp/x.so\nDEMO_NAMESPACE=rv\n")
    check("PATH" not in settings, "PATH is not applied")
    check("PYTHONPATH" not in settings, "PYTHONPATH is not applied")
    check("LD_PRELOAD" not in settings, "LD_PRELOAD is not applied")
    check(settings.get("DEMO_NAMESPACE") == "rv", "the legitimate key is still applied")
    check(len(problems) == 3, f"each rejected key is reported (got {len(problems)})")
    check(all("ignored" in p for p in problems),
          "the report says the key was ignored rather than failing silently")


def test_malformed_lines_are_reported_not_raised() -> None:
    """A line with no '=' is data, not an exception."""
    settings, problems = localenv.parse("this is not a setting\nDEMO_NAMESPACE=rv\n")
    check(settings == {"DEMO_NAMESPACE": "rv"}, "the good line is still applied")
    check(len(problems) == 1 and "no '='" in problems[0],
          f"the malformed line is reported (got {problems})")


def test_precedence_environment_beats_file() -> None:
    """A variable already in the environment is kept; an unset one is taken from the file."""
    saved = {k: os.environ.get(k) for k in ("DEMO_NAMESPACE", "DEMO_AWS_PROFILE")}
    try:
        os.environ["DEMO_NAMESPACE"] = "from-env"
        os.environ.pop("DEMO_AWS_PROFILE", None)
        with tempfile.TemporaryDirectory() as d:
            (pathlib.Path(d) / localenv.FILENAME).write_text(
                "DEMO_NAMESPACE=from-file\nDEMO_AWS_PROFILE=from-file\n")
            res = localenv.load(d)

        check(os.environ["DEMO_NAMESPACE"] == "from-env",
              "the real environment WINS over the file")
        check("DEMO_NAMESPACE" in res["already_set"],
              "the kept-from-environment key is reported as such")
        check(os.environ.get("DEMO_AWS_PROFILE") == "from-file",
              "an unset key is taken FROM the file")
        check(res["applied"].get("DEMO_AWS_PROFILE") == "from-file",
              "the applied key is reported with its value")
        check(localenv.FILENAME in (res["path"] or ""), "the file path is reported")
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_describe_shows_the_effective_value_for_kept_keys() -> None:
    """A key the environment won must print the value that WON, not just its name.

    `kept env DEMO_AWS_PROFILE (already set)` named the setting without saying which
    profile the run was about to use, which is the one thing the reader needs.
    """
    saved = os.environ.get("DEMO_AWS_PROFILE")
    try:
        os.environ["DEMO_AWS_PROFILE"] = "my-profile"
        with tempfile.TemporaryDirectory() as d:
            (pathlib.Path(d) / localenv.FILENAME).write_text(
                "DEMO_AWS_PROFILE=from-file\nDEMO_NAMESPACE=rv\n")
            text = localenv.describe(localenv.load(d))

        check("DEMO_AWS_PROFILE=my-profile" in text,
              "the kept-env line shows the EFFECTIVE value (the environment's)")
        check("from-file" not in text,
              "and not the file's value, which did not win")
        check("DEMO_NAMESPACE=rv" in text, "applied keys still show their value")
    finally:
        if saved is None:
            os.environ.pop("DEMO_AWS_PROFILE", None)
        else:
            os.environ["DEMO_AWS_PROFILE"] = saved


def test_describe_redacts_credential_values() -> None:
    """AWS_* passes the key allowlist, so credential values must never be printed."""
    saved = {k: os.environ.get(k) for k in
             ("AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_REGION")}
    try:
        os.environ["AWS_SECRET_ACCESS_KEY"] = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
        os.environ["AWS_SESSION_TOKEN"] = "FwoGZXIvYXdzEBYaD" * 3
        os.environ["AWS_REGION"] = "us-west-2"
        with tempfile.TemporaryDirectory() as d:
            (pathlib.Path(d) / localenv.FILENAME).write_text(
                "AWS_SECRET_ACCESS_KEY=x\nAWS_SESSION_TOKEN=y\nAWS_REGION=eu-west-1\n")
            text = localenv.describe(localenv.load(d))

        check("wJalrXUtnFEMI" not in text, "a secret access key value is NOT printed")
        check("FwoGZXIvYXdzEBYaD" not in text, "a session token value is NOT printed")
        check("redacted" in text, "the redaction is visible rather than the line vanishing")
        check("AWS_REGION=us-west-2" in text,
              "a non-credential AWS_* value is still shown in full")
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_missing_file_is_not_an_error() -> None:
    """No demo_local.env is the normal case: an empty result, nothing applied.

    find() looks in `start` AND the current directory, so this has to run with cwd
    somewhere without the file. The repo root usually has one once you have made it,
    which is exactly why the cwd is moved here rather than the fallback removed.
    """
    saved_cwd = os.getcwd()
    with tempfile.TemporaryDirectory() as d:
        try:
            os.chdir(d)
            res = localenv.load(d)
        finally:
            os.chdir(saved_cwd)
    check(res["path"] is None, "path is None when the file is absent")
    check(res["applied"] == {} and res["problems"] == [],
          "nothing applied and nothing reported")
    check("none" in localenv.describe(res), "describe() says so in one readable line")


def test_cwd_is_searched_when_start_has_no_file() -> None:
    """A file in the current directory is found when `start` has none."""
    saved_cwd = os.getcwd()
    with tempfile.TemporaryDirectory() as start, tempfile.TemporaryDirectory() as here:
        (pathlib.Path(here) / localenv.FILENAME).write_text("DEMO_SEED=1\n")
        try:
            os.chdir(here)
            res = localenv.load(start)
        finally:
            os.chdir(saved_cwd)
    check(res["path"] is not None and here in res["path"],
          "the current directory is searched as a fallback")


def test_notebooks_load_before_importing_config() -> None:
    """Each AWS notebook loads the file ABOVE its defaults and above the config import.

    config instantiates SIZING / COST / AWS at import, so an override applied afterwards
    is a silent no-op. Order is the whole correctness property here, so pin it.
    """
    for name in ("04_aws_setup_and_publish", "05_aws_consumers_and_drift",
                 "06_aws_cost_levers_live", "99_cleanup"):
        text = pathlib.Path(f"nbsrc/{name}.py").read_text()
        i_load = text.find("localenv.load(_pkg)")
        i_default = text.find('os.environ.setdefault("DEMO_MODE"')
        i_config = text.find("from reinvent_demo import", i_load if i_load > 0 else 0)
        # The config import is the one that pulls in config; find the line naming it.
        i_config = min((text.find(line) for line in text.splitlines()
                        if line.startswith("from reinvent_demo import") and "config" in line),
                       default=-1)
        check(i_load > 0, f"{name}: loads demo_local.env")
        check(0 < i_load < i_default,
              f"{name}: the file is loaded BEFORE the notebook's own defaults")
        check(0 < i_load < i_config,
              f"{name}: the file is loaded BEFORE reinvent_demo.config is imported")


def main() -> int:
    print("test_localenv: demo_local.env precedence, narrowness, and load order")
    test_parse_shapes()
    test_narrow_key_allowlist()
    test_malformed_lines_are_reported_not_raised()
    test_precedence_environment_beats_file()
    test_describe_shows_the_effective_value_for_kept_keys()
    test_describe_redacts_credential_values()
    test_missing_file_is_not_an_error()
    test_cwd_is_searched_when_start_has_no_file()
    test_notebooks_load_before_importing_config()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all local-override checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
