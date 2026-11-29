"""Credential-free tests for the AIM363 demo.

Dependency-free, runnable modules. Each is invoked directly, e.g.:

    ./.venv/bin/python -m tests.test_config_apps

Tests run under DEMO_MODE=local and make no AWS call, matching the repo's
credential-free check convention (see local_checks.py).

WHY THIS FILE SETS DEMO_STATE_DIR
---------------------------------
Importing `reinvent_demo.config` creates its state directories, and several app functions
write demo artifacts as a side effect. Thirty of these modules did not set
DEMO_STATE_DIR, so they wrote into the default `.demo_state` -- the same directory the AWS
notebooks use.

That is not a tidiness problem. Measured on the real `.demo_state` after a live run: 557
of 771 captured moments were local-mode records written by these tests, including a triage
route whose endpoint was named `qwen3-triage-fake`. `demo_feed` excludes other-mode
records so none of them can reach a screen, but the demo console still had to explain 557
exclusions, and a fake was briefly the only candidate Beat 1 could have paired against a
real knowledge base answer.

This package is imported before any `tests.test_*` module, so setting the variable here
isolates all of them at once, without thirty copies of the same three lines. A module that
sets it itself still wins, because setdefault does not override.

The directory is per-process and left on disk: tests assert on what they wrote, and a
tmpdir removed at import would break that. It lives under the system temp dir, so it is
not the repo's and not the notebooks'.
"""

import os as _os
import pathlib as _pathlib
import tempfile as _tempfile

# WHY THIS FILE ALSO CLEARS THE OTHER DEMO_ VARIABLES
# ---------------------------------------------------
# Several modules assert a CONFIGURED DEFAULT: that `kb_name` is
# "aim363-anycompany-products", that `qwen_instance` is "ml.g4dn.12xlarge". Those
# assertions silently depend on the shell being clean, so a developer who had sourced
# their own env file saw failures that said nothing about the repo. It happened here: one
# `. ./demo_local.env` leaked DEMO_NAMESPACE into a shell and `test_config_apps` started
# reporting that kb_name did not equal its default, which was true and useless.
#
# It matters more for anyone who clones this: the README tells a reader to set
# DEMO_NAMESPACE when their account has other users, so an exported namespace is the
# expected state, not an unusual one. A suite that fails in that state is a suite nobody
# trusts on their second day.
#
# Cleared before any test module is imported, so a test that sets a variable deliberately
# still gets it: `test_no_account_defaults` sets DEMO_NAMESPACE inside the test body and
# re-imports config, which is unaffected by this.
#
# DEMO_MODE and DEMO_STATE_DIR are set below rather than cleared, because every module
# needs them and setdefault lets a module choose its own.
for _var in [v for v in _os.environ if v.startswith("DEMO_")
             if v not in ("DEMO_MODE", "DEMO_STATE_DIR")]:
    del _os.environ[_var]

_os.environ.setdefault("DEMO_MODE", "local")

# One directory per interpreter, named so a stray one is identifiable.
_os.environ.setdefault(
    "DEMO_STATE_DIR",
    str(_pathlib.Path(_tempfile.gettempdir()) / f"aim363-tests-{_os.getpid()}"),
)
