"""Test: this repo ships no account to run in.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_no_account_defaults

The SMUS domain id, project id and bucket used to be code defaults in `config.AwsConfig`,
and notebook 04 re-asserted two of them with `os.environ.setdefault`. That is the one
thing a repo published for other people to run in their own accounts cannot do. A reader
who skipped the setup got an AccessDenied naming a domain they had never heard of, with
nothing to indicate which variable to set, and every clone carried those identifiers.

Three properties hold the fix up:

  1. Nothing identifying an account appears as a default, in source or in a notebook.
     Checked by pattern, not by naming the old values, so the guard still works after
     someone else's ids pass through.

  2. An unconfigured AWS-mode run fails with a sentence naming the variables. Failing
     late, inside boto3, is how the original problem stayed invisible.

  3. Local mode needs none of it. Notebooks 00 to 03 are the on-ramp: they run with no
     AWS configuration and no spend, and a guard that broke that would push a reader
     straight to the expensive path.
"""

from __future__ import annotations

import os
import pathlib
import re
import sys

os.environ.setdefault("DEMO_MODE", "local")

ROOT = pathlib.Path(__file__).resolve().parent.parent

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


# A DataZone domain id, a 12-digit account id, and a SMUS project id. Patterns rather
# than the author's literal values, so this keeps working for whoever runs it next.
PATTERNS = (
    ("a DataZone domain id", re.compile(r"\bdzd-[a-z0-9]{10,}\b")),
    ("a 12-digit AWS account id", re.compile(r"(?<!\d)\d{12}(?!\d)")),
)

# Where a real identifier is legitimate: documentation that tells a reader what to set,
# and test fixtures that need an account-shaped string. The placeholder AWS's own docs
# use is allowed everywhere, because a reader recognises it as fake on sight.
ALLOWED_LITERALS = ("123456789012", "111111111111", "111122223333", "000000000000")


def _offending(text: str) -> list[str]:
    out = []
    for what, pattern in PATTERNS:
        for hit in pattern.findall(text):
            if hit not in ALLOWED_LITERALS:
                out.append(f"{what}: {hit}")
    return out


def test_no_identifiers_in_the_package() -> None:
    """The library carries no account, in code or in a comment.

    Comments count. The comment above `AwsConfig` used to record the domain, the project
    and the account as "verified defaults", which is how they became defaults.
    """
    for path in sorted((ROOT / "reinvent_demo").glob("*.py")):
        hits = _offending(path.read_text())
        check(not hits, f"reinvent_demo/{path.name} names no account"
                        + (f" -- found {hits[:3]}" if hits else ""))


def test_no_identifiers_in_the_notebook_sources() -> None:
    for path in sorted((ROOT / "nbsrc").glob("*.py")):
        hits = _offending(path.read_text())
        check(not hits, f"nbsrc/{path.name} names no account"
                        + (f" -- found {hits[:3]}" if hits else ""))


def test_localenv_loads_before_any_setdefault() -> None:
    """Order is load-bearing, and getting it wrong looks like a different bug.

    `localenv.load()` applies demo_local.env with setdefault semantics, so the real
    environment wins. `os.environ.setdefault("DEMO_DOMAIN_ID", "")` therefore does not
    FETCH anything: it only refrains from clobbering what load() already put there.

    Reverse the two and the empty string is set first, load() records DEMO_DOMAIN_ID as
    already_set and skips it, and the notebook stops saying the variable is unset while
    the reader is looking at it in demo_local.env. Nothing else would point at the cause.
    """
    for path in sorted((ROOT / "nbsrc").glob("*.py")):
        src = path.read_text()
        load_at = src.find("localenv.load(")
        first_sd = min((m.start() for m in re.finditer(r'setdefault\("DEMO_', src)),
                       default=-1)
        if load_at < 0 or first_sd < 0:
            continue
        check(load_at < first_sd,
              f"{path.name}: localenv.load() runs before the first DEMO_ setdefault "
              f"(load at {load_at}, setdefault at {first_sd})")


def test_the_notebooks_do_not_default_the_settings() -> None:
    """`setdefault` with a real value is a default wearing a different hat."""
    for path in sorted((ROOT / "nbsrc").glob("*.py")):
        src = path.read_text()
        for var in ("DEMO_DOMAIN_ID", "DEMO_PROJECT_ID", "DEMO_BUCKET"):
            for m in re.finditer(rf'setdefault\("{var}",\s*"([^"]*)"\)', src):
                check(m.group(1) == "",
                      f"{path.name}: {var} is left empty for the reader to fill "
                      f"(found {m.group(1)!r})")


def test_an_unconfigured_aws_run_says_what_to_set() -> None:
    for var in ("DEMO_DOMAIN_ID", "DEMO_PROJECT_ID", "DEMO_BUCKET"):
        os.environ.pop(var, None)
    os.environ["DEMO_MODE"] = "aws"
    for mod in [m for m in list(sys.modules) if m.startswith("reinvent_demo")]:
        del sys.modules[mod]
    from reinvent_demo import config

    check(config.AWS.domain_id == "" and config.AWS.project_id == ""
          and config.AWS.bucket == "",
          "an unconfigured run holds empty settings, not someone else's")
    # "//dev/aim363-demo" is a syntactically fine prefix that points nowhere, so an
    # unconfigured run would have written somewhere that looked deliberate.
    check(config.AWS.prefix == "",
          f"and derives no S3 prefix from them (got {config.AWS.prefix!r})")
    reason = config.aws_settings_missing_reason()
    for var in ("DEMO_DOMAIN_ID", "DEMO_PROJECT_ID", "DEMO_BUCKET"):
        check(var in reason, f"the reason names {var}")
    check("env.example.sh" in reason, "and points at the file to copy")
    check("local mode" in reason.lower(), "and says local mode needs none of it")
    raised = ""
    try:
        config.require_aws_settings()
    except RuntimeError as exc:
        raised = str(exc)
    check(raised == reason, "require_aws_settings raises exactly that sentence")


def test_local_mode_needs_no_aws_configuration() -> None:
    """The on-ramp has to keep working with nothing set."""
    for var in ("DEMO_DOMAIN_ID", "DEMO_PROJECT_ID", "DEMO_BUCKET"):
        os.environ.pop(var, None)
    os.environ["DEMO_MODE"] = "local"
    for mod in [m for m in list(sys.modules) if m.startswith("reinvent_demo")]:
        del sys.modules[mod]
    from reinvent_demo import config, scenario, source  # noqa: F401

    check(config.IS_LOCAL, "local mode imports with no AWS settings")
    check(config.aws_settings_missing_reason() != "",
          "the reason is still available, so a notebook can print it if it wants")
    v2 = source.generate(config.DATA_VERSION_AFTER)
    check(len(v2.products) > 0,
          f"and the local data generates ({len(v2.products)} products)")


def test_the_suite_ignores_the_developers_environment() -> None:
    """A reader who exported DEMO_NAMESPACE must not see failures because of it.

    Several modules assert a configured default, and those assertions depend on the shell
    being clean. One sourced env file leaked DEMO_NAMESPACE here and `test_config_apps`
    began reporting that kb_name did not equal its default: true, and useless. The README
    tells a reader to set DEMO_NAMESPACE when their account has other users, so an
    exported namespace is the expected state for anyone who clones this.

    `tests/__init__.py` clears them before any test module is imported, which is the same
    move it already made for DEMO_STATE_DIR.
    """
    init = (ROOT / "tests" / "__init__.py").read_text()
    check('v.startswith("DEMO_")' in init,
          "the test package clears inherited DEMO_ variables")
    check('"DEMO_MODE", "DEMO_STATE_DIR"' in init,
          "keeping the two every module needs")
    # Proof rather than inspection: set one and confirm config does not see it.
    os.environ["DEMO_KB_NAME"] = "someone-elses-kb"
    for mod in [m for m in list(sys.modules) if m.startswith("reinvent_demo")]:
        del sys.modules[mod]
    import importlib
    importlib.reload(sys.modules[__package__])
    from reinvent_demo import config
    check(config.AWS.kb_name != "someone-elses-kb",
          f"an inherited DEMO_KB_NAME does not reach config (got {config.AWS.kb_name})")
    os.environ.pop("DEMO_KB_NAME", None)


def test_every_created_name_is_namespaced() -> None:
    """Two people in one account must not create objects with the same names.

    The orchestrator runtime was the last one left out. `orchestrator.route` reuses a
    runtime that already carries the configured name rather than creating one, so a
    shared account meant invoking someone else's runtime, pointed at whichever source
    digest deployed last, and getting a plausible answer back.

    AgentCore names allow alphanumerics and underscores only, so this one namespaces with
    an underscore while the rest use a dash.
    """
    import re as _re
    os.environ["DEMO_MODE"] = "aws"
    for var, val in (("DEMO_NAMESPACE", "attendee7"), ("DEMO_DOMAIN_ID", "dzd-test"),
                     ("DEMO_PROJECT_ID", "p1"), ("DEMO_BUCKET", "b-123456789012")):
        os.environ[var] = val
    os.environ.pop("DEMO_ORCH_RUNTIME_NAME", None)
    for mod in [m for m in list(sys.modules) if m.startswith("reinvent_demo")]:
        del sys.modules[mod]
    from reinvent_demo import config

    named = {
        "orchestrator runtime": config.AWS.orchestrator_runtime_name,
        "knowledge base": config.AWS.kb_name,
        "asset prefix": config.ASSET_PREFIX,
        "s3 prefix": config.AWS.prefix,
    }
    for what, value in named.items():
        check("attendee7" in value, f"{what} carries the namespace ({value})")
    check(_re.fullmatch(r"[A-Za-z0-9_]+", config.AWS.orchestrator_runtime_name) is not None,
          f"and the runtime name stays valid for AgentCore "
          f"({config.AWS.orchestrator_runtime_name})")
    for var in ("DEMO_NAMESPACE", "DEMO_DOMAIN_ID", "DEMO_PROJECT_ID", "DEMO_BUCKET"):
        os.environ.pop(var, None)


def test_an_unnamespaced_banner_says_the_names_are_shared() -> None:
    """Correct in your own account, a hazard in a shared one. The banner says which."""
    os.environ["DEMO_MODE"] = "local"
    os.environ.pop("DEMO_NAMESPACE", None)
    for mod in [m for m in list(sys.modules) if m.startswith("reinvent_demo")]:
        del sys.modules[mod]
    from reinvent_demo import config

    line = next(l for l in config.banner().split("\n") if l.startswith("namespace"))
    check("shared" in line, f"the banner names the consequence ({line[:70]!r})")
    check("DEMO_NAMESPACE" in line, "and the variable that fixes it")


def test_redact_refuses_when_it_cannot_tell_what_to_replace() -> None:
    """A safety flag that quietly does less than asked is worse than one that stops.

    Deriving the account from the bucket introduced this: a shell without DEMO_BUCKET set
    yields no account rule, and the first build after that change wrote a published file
    carrying the real account id 4,847 times while printing that it had redacted
    something. The flag now refuses.
    """
    os.environ["DEMO_MODE"] = "aws"
    for var in ("DEMO_BUCKET", "DEMO_REDACT_ACCOUNT"):
        os.environ.pop(var, None)
    for mod in [m for m in list(sys.modules) if m.startswith("reinvent_demo")]:
        del sys.modules[mod]
    from reinvent_demo import demo_console

    check(demo_console._account_id() == "",
          "with no bucket and no override, no account can be derived")
    out = ROOT / ".redact_probe.html"
    out.unlink(missing_ok=True)
    raised = ""
    try:
        demo_console.main(["--redact", "--out", str(out)])
    except SystemExit as exc:
        raised = str(exc)
    check("cannot tell which AWS account" in raised,
          f"--redact refuses and says why ({raised[:60]!r})")
    check("DEMO_REDACT_ACCOUNT" in raised and "DEMO_BUCKET" in raised,
          "naming both ways to tell it")
    check(not out.exists(), "and writes no file rather than an unredacted one")
    out.unlink(missing_ok=True)


def test_no_personal_resource_names_in_the_published_files() -> None:
    """Two identifiers that have no shape for a pattern to catch, so they need naming.

    `publish.py` scans for a domain, an account and a project because those have shapes.
    A local AWS profile name and an AgentCore runtime suffix do not, and both rode along
    unnoticed: four notebooks defaulted `DEMO_AWS_PROFILE` to the author's own profile,
    and the author's live runtime id was a literal in one docstring and five test
    fixtures. Neither is a credential. Both name a resource in one specific account, and
    a reader who hits the banner line about a profile they have never configured has no
    way to tell whether they misconfigured something.

    The literals are assembled from halves on purpose. Written whole, this file would be
    the thing it is checking for, which has now happened to five separate guards here.

    What ships is read from `publish.sources()` rather than a directory walk, so a file
    added to the publish list is scanned without anyone remembering to add it.

    The built console is exempt, and only it. Source code must not name one account's
    resources, but that file IS a record of one real run, and the runtime id in it sits
    inside an ARN whose account `--redact` already replaced:
    `arn:aws:bedrock-agentcore:us-west-2:111111111111:runtime/aim363_orchestrator-...`.
    It resolves to nothing, which the footer states. Scrubbing the runtime name while
    leaving the request ids, session ids and log group beside it would be the
    half-redaction the console's own comments argue against.
    """
    sys.path.insert(0, str(ROOT))
    import publish

    forbidden = {
        "the author's local AWS profile": "smus" + "-dev",
        "a live AgentCore runtime suffix": "6grlx" + "68Fnc",
    }
    CAPTURED = ("demos/demo_console.html",)
    scanned = 0
    offenders: list[str] = []
    for rel in publish.sources():
        if rel.suffix not in publish.SCANNED_SUFFIXES or str(rel) in CAPTURED:
            continue
        text = (ROOT / rel).read_text(errors="replace")
        scanned += 1
        for what, needle in forbidden.items():
            if needle in text:
                offenders.append(f"{rel}: {what}")
    check(scanned > 50, f"the guard read the real publish list ({scanned} files)")
    check(len(CAPTURED) == 1 and CAPTURED[0] in {str(r) for r in publish.sources()},
          "the one exempt file is a published captured artifact, not a stale entry")
    for what in forbidden:
        hits = [o for o in offenders if o.endswith(what)]
        check(not hits, f"nothing published names {what}" + (f" -- {hits[:3]}" if hits else ""))

    # Nothing dot-prefixed, anywhere in a published path. INCLUDE_DIRS is walked with
    # rglob("*"), which happily returns `.DS_Store` and `.ipynb_checkpoints`; one
    # `reinvent_demo/.DS_Store` reached the samples repo that way. Naming each offender in
    # EXCLUDE only covers the ones already seen, so the rule is the shape, not the list.
    dotted = [str(r) for r in publish.sources()
              if any(part.startswith(".") for part in r.parts)]
    check(not dotted, f"no dot-prefixed file is published {dotted[:3]}")

    # The two publish-list decisions that the above would not notice.
    names = {str(r) for r in publish.sources()}
    check("demo_local.env.example" in names,
          "the settings file RUNBOOK.md step 1 copies is published")
    check(not any(n.startswith("Cross-Platform-AIM363") for n in names),
          "and the conference abstract is not")
    excluded = " ".join(name for name, _ in publish.EXCLUDE)
    check("Cross-Platform-AIM363" in excluded,
          "with the abstract listed as a deliberate exclusion, not just absent")
    readme = (ROOT / "README.md").read_text()
    check("Cross-Platform-AIM363-Your" not in readme,
          "and the README does not link to a file the published tree lacks")
    sys.path.remove(str(ROOT))


def test_the_redaction_rules_are_discovered_not_written_down() -> None:
    """The console's redaction targeted the author's account as a literal.

    Wrong twice over in a published repo: it ships an identifier nobody needs, and it
    would scrub the author's account rather than the one the reader ran in.
    """
    os.environ["DEMO_MODE"] = "local"
    for mod in [m for m in list(sys.modules) if m.startswith("reinvent_demo")]:
        del sys.modules[mod]
    from reinvent_demo import demo_console

    src = pathlib.Path(demo_console.__file__).read_text()
    check(not _offending(src), f"demo_console.py names no account {_offending(src)[:2]}")
    check("DEMO_REDACT_ACCOUNT" in src, "the account to scrub can be set explicitly")
    check("rsplit" in src, "or is derived from the configured bucket's suffix")
    check("pathlib.Path.home()" in src, "and the home path comes from the environment")
    rules = demo_console.redaction_rules()
    check(all(needle for _, needle, _ in rules),
          "a rule with nothing to match is dropped rather than matching everything")


def main() -> int:
    print("test_no_account_defaults: this repo ships no account to run in")
    test_no_identifiers_in_the_package()
    test_no_identifiers_in_the_notebook_sources()
    test_localenv_loads_before_any_setdefault()
    test_the_notebooks_do_not_default_the_settings()
    test_an_unconfigured_aws_run_says_what_to_set()
    test_local_mode_needs_no_aws_configuration()
    test_the_suite_ignores_the_developers_environment()
    test_every_created_name_is_namespaced()
    test_an_unnamespaced_banner_says_the_names_are_shared()
    test_redact_refuses_when_it_cannot_tell_what_to_replace()
    test_no_personal_resource_names_in_the_published_files()
    test_the_redaction_rules_are_discovered_not_written_down()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all no-account-default checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
