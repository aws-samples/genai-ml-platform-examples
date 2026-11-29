"""Load per-machine DEMO_* settings from a gitignored file, before config is imported.

WHY THIS EXISTS

The notebooks carry their settings as `os.environ.setdefault(...)` calls in the setup
cell, which is right for the committed defaults: they are visible on a projector and they
are safe (local mode, cost guards off, no namespace). But a real run needs values that
must NOT be committed, and there was nowhere to put them:

  * account-specific       DEMO_KB_ROLE_ARN, DEMO_BUCKET, DEMO_DOMAIN_ID
  * person-specific        DEMO_NAMESPACE, DEMO_AWS_PROFILE
  * cost guards switched on DEMO_DEPLOY_ORCHESTRATOR=1, DEMO_LAUNCH_TRAINING=1

Typing them into the generated `.ipynb` loses them on the next `build_notebooks.py`, and
typing them into `nbsrc` commits an account id and a cost guard left on. A shell export
does not reach a notebook kernel, which is the whole reason DEMO_AWS_PROFILE lives in the
setup cell in the first place.

So: a gitignored `demo_local.env` next to the package, read in the setup cell BEFORE
`reinvent_demo.config` is imported. config instantiates SIZING / COST / AWS at import
time, so anything applied after that import is a silent no-op.

PRECEDENCE (highest first)

  1. the real environment -- a shell export or a kernel variable already set
  2. demo_local.env
  3. the notebook's own setdefault defaults

Achieved by applying the file with setdefault: an existing value is left alone, and the
notebook's later setdefault calls find the key already present and do nothing.

NOT FOR SECRETS. Settings only. Access keys and session tokens belong in the AWS
credential chain (a named profile, SSO, or the instance/kernel role); DEMO_AWS_PROFILE
names which one to use. Keys are restricted to the DEMO_ / AWS_ prefixes so a stray file
cannot repoint PATH or inject anything into the interpreter.
"""

from __future__ import annotations

import os
import pathlib

FILENAME = "demo_local.env"

# Only settings this demo reads. A file is data, not a licence to mutate the environment:
# without this an editing slip (or a copied-in snippet) could set PATH, PYTHONPATH or
# LD_PRELOAD and change what the kernel executes.
ALLOWED_PREFIXES = ("DEMO_", "AWS_")


def _strip_value(raw: str) -> str:
    """Trim a value and remove one matching pair of surrounding quotes."""
    v = raw.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        return v[1:-1]
    return v


def parse(text: str) -> tuple[dict[str, str], list[str]]:
    """Parse KEY=VALUE lines into (settings, problems).

    Accepts blank lines, `#` comments, and an optional leading `export `. Problems are
    returned as data rather than raised: a malformed line in a personal settings file
    should be REPORTED in the notebook, not crash the setup cell, and not be silently
    dropped either (a typo'd key that quietly does nothing is how a run ends up pointed at
    the wrong account).
    """
    settings: dict[str, str] = {}
    problems: list[str] = []
    for n, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[len("export "):].lstrip()
        if "=" not in s:
            problems.append(f"line {n}: no '=' in {line.strip()!r}")
            continue
        key, _, value = s.partition("=")
        key = key.strip()
        if not key:
            problems.append(f"line {n}: empty key")
            continue
        if not key.startswith(ALLOWED_PREFIXES):
            problems.append(
                f"line {n}: {key} ignored, only "
                f"{' / '.join(p + '*' for p in ALLOWED_PREFIXES)} keys are read")
            continue
        settings[key] = _strip_value(value)
    return settings, problems


def find(start=None) -> pathlib.Path | None:
    """Locate `demo_local.env`: next to the package, else in the current directory."""
    candidates = []
    if start:
        candidates.append(pathlib.Path(start))
    try:
        candidates.append(pathlib.Path.cwd())
    except OSError:
        pass
    for base in candidates:
        hit = base / FILENAME
        if hit.is_file():
            return hit
    return None


def load(start=None) -> dict:
    """Apply `demo_local.env` to os.environ with setdefault, and report what happened.

    Returns {"path", "applied", "already_set", "problems"}. Call it AFTER sys.path points
    at the package and BEFORE importing reinvent_demo.config.
    """
    path = find(start)
    if path is None:
        return {"path": None, "applied": {}, "already_set": [], "problems": []}

    settings, problems = parse(path.read_text())
    applied: dict[str, str] = {}
    already: list[str] = []
    for key, value in settings.items():
        if key in os.environ:
            already.append(key)  # the real environment wins
            continue
        os.environ[key] = value
        applied[key] = value
    return {"path": str(path), "applied": applied, "already_set": already,
            "problems": problems}


def describe(result: dict) -> str:
    """One short block for the notebook to print, so the run's inputs are on the slide."""
    if result.get("path") is None:
        return (f"local overrides : none ({FILENAME} not found; using the notebook "
                f"defaults below)")
    lines = [f"local overrides : {result['path']}"]
    for key, value in sorted(result.get("applied", {}).items()):
        lines.append(f"  set           {key}={_display(key, value)}")
    for key in sorted(result.get("already_set", [])):
        # Show the EFFECTIVE value, which is the environment's, not the file's. Printing
        # only the key name said a setting was overridden without saying what won, which
        # is the one thing the reader needs: "kept env DEMO_AWS_PROFILE" gives no way to
        # tell which profile the run is about to use.
        lines.append(f"  kept env      {key}={_display(key, os.environ.get(key, ''))} "
                     f"(environment wins over the file)")
    for problem in result.get("problems", []):
        lines.append(f"  IGNORED       {problem}")
    return "\n".join(lines)


# Substrings that mark a value as a credential rather than a setting. The AWS_ prefix is
# allowed through parse(), and AWS_SECRET_ACCESS_KEY / AWS_SESSION_TOKEN match it, so a
# value present in the environment would otherwise be printed into notebook output that
# gets shown on a projector and committed in executed notebooks.
_SECRET_MARKERS = ("SECRET", "TOKEN", "PASSWORD", "PASSWD", "CREDENTIAL", "ACCESS_KEY")


def _display(key: str, value: str) -> str:
    """The value as it is safe to print: masked when the key names a credential."""
    if any(m in key.upper() for m in _SECRET_MARKERS):
        return f"<redacted: {len(value)} chars>" if value else "<empty>"
    return value if value != "" else "(empty)"
