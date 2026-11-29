#!/usr/bin/env python3
"""Stage this demo for publication into a samples repository.

    python3 publish.py --to ../genai-ml-platform-examples/demo-apps/customer-support-agent
    python3 publish.py --to <dest> --check     # report, copy nothing

Why a script and not a one-time copy. A copy diverges the moment someone files an issue
against the published tree while this one keeps moving, and nobody remembers which is
canonical. Running this again is cheap, so this repo stays the source and the published
tree stays a build output you can diff.

What it refuses to do is the point. It copies an explicit list, never a whole tree, so a
new file is published deliberately rather than by being in the directory. It greps the
staged result for anything shaped like an AWS account, a DataZone domain or a SMUS project
id, and fails with the file and line rather than warning. The demo's own notebooks used to
default to the author's domain; this is the check that would have caught it.
"""

from __future__ import annotations

import argparse
import pathlib
import re
import shutil
import sys

ROOT = pathlib.Path(__file__).resolve().parent

# Published, in full. Keep the tests and the local notebooks: they are the two things
# that make this usable by someone else. The tests are credential-free, so a reader can
# change something and know they did not break it, and notebooks 00 to 03 run with no
# account and no spend, which is how a reader decides whether the AWS path is worth it.
INCLUDE_DIRS = (
    "reinvent_demo",
    "nbsrc",
    "notebooks",
    "tests",
)

INCLUDE_FILES = (
    "README.md",
    # MIT-0, verbatim from the samples repo root. The destination root carries one, so a
    # folder copy is strictly redundant there -- but `mediflow` and `health-app` both have
    # their own, and someone who downloads this one directory should be able to read the
    # terms without going back for them.
    "LICENSE",
    "RUNBOOK.md",
    "env.example.sh",
    # The settings file RUNBOOK.md's first setup step tells the reader to copy. Left out,
    # that step failed on a missing file in the published tree while working here, which
    # is the failure mode this whole script exists to prevent.
    "demo_local.env.example",
    "requirements.txt",
    "build_notebooks.py",
    "run_local_tests.py",
    "local_checks.py",
    "publish.py",
    # The built console, redacted. A reader who has not run anything otherwise has
    # nothing to look at, and this is the most legible artifact in the repo. It is only
    # publishable because the scan below checks it: `--redact` replaces the account,
    # domain, project and home path, and `publish.py --check` refuses if any survive.
    "demos/demo_console.html",
)

# Never published, with the reason, because "why is this missing" is a question someone
# will ask. Matched against the path relative to the repo root.
EXCLUDE = (
    (".demo_state", "run artifacts and evidence from someone else's account"),
    (".demo_state-local", "local rehearsal artifacts"),
    (".kiro", "this repo's own specs and planning notes"),
    ("CHANGES.md", "development history of this repo, not of the sample"),
    ("demo_local.env", "a filled-in environment file, by definition account-specific"),
    # The conference abstract and its source documents. The talk is the context this code
    # was written for, not part of the sample, and the abstract names its presenters. The
    # README used to open with a link to it, so dropping the file means dropping the link
    # too -- a published README whose first sentence 404s is worse than no link.
    ("Cross-Platform-AIM363-Your data is your AI advantage-vittal-tzeveleka.md",
     "conference abstract: context for the talk, not part of the sample"),
    ("__pycache__", "compiled bytecode"),
    (".git", "history"),
    # An INCLUDE_DIRS entry is walked with rglob("*"), which does not skip dotfiles, so
    # macOS and Jupyter leave things in a published directory that nobody chose to ship.
    # One `reinvent_demo/.DS_Store` was copied into the samples repo before this existed.
    # test_no_account_defaults additionally refuses ANY dot-prefixed published path, so a
    # name not listed here fails the suite instead of riding along.
    (".DS_Store", "macOS directory metadata"),
    (".ipynb_checkpoints", "Jupyter autosaves of the notebooks"),
    # Only the console ships from demos/. These four are per-app scripts that predate the
    # notebooks, are not exercised by the test suite or run_local_tests.py, and would be
    # published unverified; demo_triage.py still names an endpoint and a region from an
    # earlier setup. The notebooks cover the same ground and are checked.
    ("demos/*.py", "per-app scripts, superseded by the notebooks and not covered by tests"),
)

# Shapes, not literals, so this keeps working after someone else's ids pass through.
FORBIDDEN = (
    ("a DataZone domain id", re.compile(r"\bdzd-[a-z0-9]{10,}\b")),
    # Bounded by non-alphanumerics, not just non-digits. The digit-only lookarounds
    # matched any 12-digit run inside a 32-character hex id, so an orchestration
    # request_id like d7c79153781e497390219519a6400bd6 was reported as an account and the
    # scan refused a file that was clean. An account id in an ARN still matches, because
    # its neighbours there are colons. Do not quote a bare 12-digit example in this file:
    # the scan reads its own source, and the first version of this comment tripped it.
    ("a 12-digit AWS account id", re.compile(r"(?<![0-9A-Za-z])\d{12}(?![0-9A-Za-z])")),
)

# Recognisable-as-fake placeholders, allowed anywhere. 123456789012 is what AWS's own
# documentation uses; the repeated digits are what the console's redaction writes.
ALLOWED = ("123456789012", "111111111111", "111122223333", "000000000000")

SCANNED_SUFFIXES = (".py", ".md", ".sh", ".ipynb", ".txt", ".html", ".json", ".yaml", ".yml")


def _excluded(rel: pathlib.PurePath) -> str:
    for name, reason in EXCLUDE:
        if name in rel.parts or rel.name == name:
            return reason
    return ""


def sources() -> list[pathlib.Path]:
    """Every file that would be published, as paths relative to the repo root."""
    out: list[pathlib.Path] = []
    for name in INCLUDE_FILES:
        p = ROOT / name
        if p.is_file():
            out.append(pathlib.Path(name))
    for d in INCLUDE_DIRS:
        for p in sorted((ROOT / d).rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(ROOT)
            if not _excluded(rel):
                out.append(rel)
    return out


def scan(paths: list[pathlib.Path], base: pathlib.Path) -> list[str]:
    """Identifier-shaped strings in the files about to be published, with line numbers."""
    problems: list[str] = []
    for rel in paths:
        if rel.suffix not in SCANNED_SUFFIXES:
            continue
        try:
            text = (base / rel).read_text(errors="replace")
        except OSError as exc:
            problems.append(f"{rel}: unreadable ({exc})")
            continue
        for lineno, line in enumerate(text.split("\n"), 1):
            for what, pattern in FORBIDDEN:
                for hit in pattern.findall(line):
                    if hit not in ALLOWED:
                        problems.append(f"{rel}:{lineno}: {what}: {hit}")
    return problems


def copy(paths: list[pathlib.Path], dest: pathlib.Path) -> int:
    for rel in paths:
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, target)
    return len(paths)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--to", default=None, help="destination directory")
    ap.add_argument("--check", action="store_true",
                    help="scan and report; copy nothing")
    args = ap.parse_args(argv)

    paths = sources()
    by_top: dict[str, int] = {}
    for rel in paths:
        by_top[rel.parts[0]] = by_top.get(rel.parts[0], 0) + 1
    print(f"{len(paths)} files to publish")
    for top, n in sorted(by_top.items()):
        print(f"   {top:24s} {n}")
    print("\nnot published:")
    for name, reason in EXCLUDE:
        # Globs are resolved so the count is real: an entry that matches nothing says so
        # rather than implying it is holding something back.
        if any(ch in name for ch in "*?"):
            hits = sorted(ROOT.glob(name))
            if hits:
                print(f"   {name:24s} {reason} ({len(hits)})")
            continue
        if (ROOT / name).exists():
            print(f"   {name:24s} {reason}")

    problems = scan(paths, ROOT)
    print()
    if problems:
        print(f"REFUSING: {len(problems)} identifier(s) in the files to publish")
        for p in problems[:25]:
            print(f"   {p}")
        if len(problems) > 25:
            print(f"   ... and {len(problems) - 25} more")
        print("\nReplace them with 123456789012 or a <placeholder>, then run again.")
        return 1
    print("scan clean: no account, domain or project id in the files to publish")

    if args.check or not args.to:
        if not args.to:
            print("\n(no --to given, nothing copied)")
        return 0

    dest = pathlib.Path(args.to).expanduser().resolve()
    if dest == ROOT:
        print("REFUSING: destination is this repo")
        return 1
    n = copy(paths, dest)
    print(f"\ncopied {n} files to {dest}")
    # The console IS copied, and this said it was not -- a leftover from before it joined
    # INCLUDE_FILES, printed one line below the count that contradicted it. What a reader
    # of this output actually needs is that the copied one is redacted, so its URIs do
    # not resolve, and the command that rebuilds it against their own run.
    print("demos/demo_console.html came along redacted: its account, domain, project and")
    print("home path are placeholders, so the source URIs on it will not resolve. To")
    print("rebuild it from your own run, in THIS repo and not the published copy:")
    print("   DEMO_MODE=aws DEMO_REDACT_ACCOUNT=<your-account> \\")
    print("     python3 -m reinvent_demo.demo_console --redact --out demos/demo_console.html")
    return 0


if __name__ == "__main__":
    sys.exit(main())
