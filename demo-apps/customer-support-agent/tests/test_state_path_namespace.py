"""Test: the teardown receipts are namespaced, so one run cannot orphan another's resources.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_state_path_namespace

Notebook 99 deletes BY RECORDED ID: it reads what 04 and 05 wrote and deletes exactly
that. So two runs under different namespaces must not share a receipt file. If they do,
the second run overwrites the first, and the first run's resources are orphaned with
nothing pointing at their ids.

`aws_publish.json` was namespaced when DEMO_NAMESPACE landed; `aws_apps.json` was missed,
which is the worse of the two: it records the knowledge base, the triage GPU endpoint and
the AgentCore orchestrator runtime, all of which bill until torn down. Both now go through
config.state_path().

`scoreboard.md` is deliberately NOT namespaced: it is an output artefact (overwriting one
loses a rendering, not a resource) and it is shared with the local-mode notebooks 00 and
03, where a namespace has no meaning.

Validates: Requirements 6.3
"""

from __future__ import annotations

import importlib
import os
import sys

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


def _config_with_namespace(ns: str):
    """Re-import config under DEMO_NAMESPACE=ns.

    config reads the namespace at IMPORT time (and builds ASSET_PREFIX, AWS and the state
    dirs from it), so a namespace cannot be changed in place -- the module has to be
    reloaded. That import-time binding is the same reason the notebooks set DEMO_* above
    the package import.
    """
    os.environ["DEMO_MODE"] = "local"
    os.environ["DEMO_NAMESPACE"] = ns
    for mod in [m for m in list(sys.modules) if m.startswith("reinvent_demo")]:
        del sys.modules[mod]
    return importlib.import_module("reinvent_demo.config")


def test_receipts_differ_between_namespaces() -> None:
    """Two namespaces produce different receipt filenames for both receipts."""
    a = _config_with_namespace("rv")
    pub_a, apps_a = a.publish_state_path(), a.apps_state_path()
    b = _config_with_namespace("other")
    pub_b, apps_b = b.publish_state_path(), b.apps_state_path()

    check(pub_a.name == "aws_publish_rv.json",
          f"publish receipt carries the namespace (got {pub_a.name})")
    check(apps_a.name == "aws_apps_rv.json",
          f"apps receipt carries the namespace (got {apps_a.name})")
    check(pub_a != pub_b,
          f"publish receipts differ across namespaces ({pub_a.name} vs {pub_b.name})")
    check(apps_a != apps_b,
          f"apps receipts differ across namespaces ({apps_a.name} vs {apps_b.name})")
    check(apps_a != pub_a, "the two receipts are distinct files within one namespace")


def test_no_namespace_keeps_the_original_filenames() -> None:
    """Empty namespace reproduces the committed demo's filenames exactly."""
    c = _config_with_namespace("")
    check(c.publish_state_path().name == "aws_publish.json",
          f"publish receipt unchanged without a namespace (got {c.publish_state_path().name})")
    check(c.apps_state_path().name == "aws_apps.json",
          f"apps receipt unchanged without a namespace (got {c.apps_state_path().name})")
    check(c.state_path("scoreboard.md").name == "scoreboard.md",
          "state_path is a no-op without a namespace")


def test_scoreboard_is_not_namespaced_by_the_notebooks() -> None:
    """The notebooks route receipts through the namespaced helpers, scoreboard directly."""
    import pathlib

    nb05 = pathlib.Path("nbsrc/05_aws_consumers_and_drift.py").read_text()
    nb99 = pathlib.Path("nbsrc/99_cleanup.py").read_text()

    check("config.apps_state_path()" in nb05,
          "notebook 05 writes the apps receipt via config.apps_state_path()")
    check("config.apps_state_path()" in nb99,
          "notebook 99 reads the apps receipt via config.apps_state_path()")
    for name, text in (("05", nb05), ("99", nb99)):
        check('STATE_DIR / "aws_apps.json"' not in text,
              f"notebook {name} no longer builds the un-namespaced aws_apps.json path")
    check('STATE_DIR / "scoreboard.md"' in nb05,
          "scoreboard.md is deliberately left un-namespaced (output artefact)")


def main() -> int:
    print("test_state_path_namespace: teardown receipts are namespaced per run")
    saved = os.environ.get("DEMO_NAMESPACE")
    try:
        test_receipts_differ_between_namespaces()
        test_no_namespace_keeps_the_original_filenames()
        test_scoreboard_is_not_namespaced_by_the_notebooks()
    finally:
        # Leave the namespace as found so a later module in the same run is unaffected.
        if saved is None:
            os.environ.pop("DEMO_NAMESPACE", None)
        else:
            os.environ["DEMO_NAMESPACE"] = saved
        for mod in [m for m in list(sys.modules) if m.startswith("reinvent_demo")]:
            del sys.modules[mod]
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all state-path namespace checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
