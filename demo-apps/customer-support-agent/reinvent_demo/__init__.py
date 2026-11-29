"""reinvent_demo -- the AIM363 "Your data is your AI advantage" running example.

AnyCompany, a retailer, runs three GenAI applications over the same support data:

    chat assistant   (RAG)        answers customer questions from a live index
    ticket triage    (fine-tune)  routes tickets to a queue + priority + citation
    refund agent     (tool use)   decides refund eligibility from policy + product

The talk's argument is that these three break in the SEAM between data and serving,
not inside any model. This package builds that break as executed code:

  Phase 1 (current state)  three consumers, three private copies of the source, each
                           refreshed on its own cadence. Marketing rewrites product
                           descriptions; the RAG index refreshes, the fine-tune does
                           not, and routing quietly degrades. Baseline evidence is
                           recorded for the Beat-5 scoreboard.

  Phase 2 (governed)       one versioned, governed data product feeds all three. A
                           change is gated by evaluation before any consumer picks it
                           up, drift is caught in minutes, and cost levers attach to
                           the serving paths.

Everything is deterministic under DEMO_SEED and runs with no AWS in DEMO_MODE=local.
"""

import pathlib as _pathlib
import sys as _sys
import time as _time

# When this interpreter first imported the package. A notebook kernel caches imported
# modules, so editing a file under reinvent_demo/ has NO effect until the kernel restarts:
# re-running the setup cell re-executes `from reinvent_demo import config` against the copy
# already in sys.modules. That failure is invisible -- the notebook runs happily and prints
# the OLD code's output -- and it has repeatedly been mistaken for a change not being
# applied, or for an AWS error. Comparing file mtimes against this timestamp turns it into
# a printed warning.
_IMPORTED_AT = _time.time()


def stale_sources() -> list[str]:
    """Names of package files modified since this interpreter imported the package."""
    here = _pathlib.Path(__file__).parent
    stale = []
    for path in sorted(here.rglob("*.py")):
        try:
            if path.stat().st_mtime > _IMPORTED_AT + 1.0:  # 1s slack for write/import race
                stale.append(str(path.relative_to(here)))
        except OSError:
            continue
    return stale


def freshness_note() -> str:
    """One line for the notebook: whether the loaded code matches the files on disk."""
    stale = stale_sources()
    if not stale:
        return "loaded code     : current (matches the files on disk)"
    listed = ", ".join(stale[:4]) + (f", +{len(stale) - 4} more" if len(stale) > 4 else "")
    return ("loaded code     : *** STALE *** this kernel imported reinvent_demo BEFORE "
            f"{listed} changed.\n"
            "                  RESTART THE KERNEL and run from the top, or you are running "
            "the old code\n"
            "                  and anything printed below may not reflect your edits.")
