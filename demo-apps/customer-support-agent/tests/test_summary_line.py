"""Test: a displayed reason is the model's conclusion, not its scratchpad.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_summary_line

Every reason / message field was built as `text.strip().splitlines()[0][:200]`, which
assumes the first line is the answer. With a reasoning model it is not. The live refund
decision reached the slide-18 artifact as

    <thinking>The product lookup shows that the return class is 'hazmat_no_ship', which
    means it is not eligible for a standard refund as per the policy. Therefore, the
    refund request will be denied.</thi

truncated mid-tag, all on one line, so the field held a preamble and the sentence the
model actually concluded with was discarded.

The verdict is unaffected either way, because `_extract_bool` reads the whole text. This
string is only what reaches a screen, which is exactly why it has to be the conclusion.

The line this module defends: the preamble is REMOVED, never rewritten, and when there is
no conclusion to show the original text is returned rather than a cleaner-looking
invention.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "local")
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="aim363-summary-test-"))
os.environ["DEMO_STATE_DIR"] = str(_TMP)

from reinvent_demo import bedrock  # noqa: E402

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


LIVE = ("<thinking>The product lookup shows that the return class is 'hazmat_no_ship', "
        "which means it is not eligible for a standard refund as per the policy. "
        "Therefore, the refund request will be denied.</thinking>\n"
        "Refund denied: the item is hazmat and cannot ship.")


# --------------------------------------------------------------------------


def test_the_live_case() -> None:
    got = bedrock.summary_line(LIVE)
    check(got == "Refund denied: the item is hazmat and cannot ship.",
          f"the conclusion is returned, not the preamble ({got!r})")
    check("<thinking>" not in got, "with no tag left in it")


def test_plain_text_is_untouched() -> None:
    check(bedrock.summary_line("Refund approved.") == "Refund approved.",
          "text with no preamble passes through")
    check(bedrock.summary_line("  Refund approved.  ") == "Refund approved.",
          "and is stripped")
    check(bedrock.summary_line("first line\nsecond line") == "first line",
          "the first line is still what is shown")


def test_other_scratchpad_spellings() -> None:
    for tag in ("thinking", "think", "reasoning", "scratchpad", "THINKING"):
        text = f"<{tag}>noise</{tag}>\nThe answer."
        check(bedrock.summary_line(text) == "The answer.",
              f"<{tag}> is removed")
    check(bedrock.summary_line("<thinking>a</THINKING>\nThe answer.") == "The answer.",
          "and the closing tag's case does not matter")


def test_multiline_block_is_removed() -> None:
    text = "<thinking>\nstep one\nstep two\n</thinking>\nDenied under the hazmat rule."
    check(bedrock.summary_line(text) == "Denied under the hazmat rule.",
          "a block spanning several lines is removed whole")


def test_nothing_is_invented_when_there_is_no_conclusion() -> None:
    """The honesty line: no conclusion means show what the model said, not a tidy guess."""
    only = "<thinking>reasoning with no answer after it</thinking>"
    got = bedrock.summary_line(only)
    check(got == only, f"a text that is ONLY a preamble is returned as-is ({got[:40]!r})")

    unclosed = "<thinking>a preamble that never closes"
    check(bedrock.summary_line(unclosed) == unclosed,
          "an unterminated block is returned as-is rather than guessed at")

    check(bedrock.summary_line("") == "", "empty stays empty")
    check(bedrock.summary_line(None) == "", "and None does not raise")


def test_the_limit_still_applies() -> None:
    check(len(bedrock.summary_line("x" * 500)) == 200, "the 200-character cap holds")
    check(len(bedrock.summary_line("x" * 500, limit=40)) == 40, "and is configurable")
    long_conclusion = "<thinking>" + "n" * 300 + "</thinking>\n" + "y" * 400
    got = bedrock.summary_line(long_conclusion)
    check(got == "y" * 200,
          "the cap applies to the CONCLUSION, not to the preamble that preceded it")


def test_every_reason_field_uses_it() -> None:
    """No first-line-of-raw-text builders left, or the leak returns somewhere else."""
    for path in ("reinvent_demo/apps.py", "reinvent_demo/bedrock.py"):
        src = pathlib.Path(path).read_text()
        check("splitlines()[0][:200]" not in src,
              f"{path} has no raw first-line reason builder left")
    apps_src = pathlib.Path("reinvent_demo/apps.py").read_text()
    check("bedrock.summary_line(final_text, prefer_prose=True)" in apps_src,
          "the refund tool-use reason goes through it, asking for prose")
    check("bedrock.summary_line(passage)" in apps_src,
          "and the chat KB message")
    bed_src = pathlib.Path("reinvent_demo/bedrock.py").read_text()
    check(bed_src.count("summary_line(res.text)") == 1,
          "the chat Converse path takes the first line as-is")
    check(bed_src.count("summary_line(res.text, prefer_prose=True)") == 1,
          "and the refund Converse path asks for prose, so a JSON verdict is not a reason")


def main() -> int:
    print("test_summary_line: show the conclusion, not the scratchpad")
    try:
        test_the_live_case()
        test_plain_text_is_untouched()
        test_other_scratchpad_spellings()
        test_multiline_block_is_removed()
        test_nothing_is_invented_when_there_is_no_conclusion()
        test_the_limit_still_applies()
        test_every_reason_field_uses_it()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all summary-line checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
