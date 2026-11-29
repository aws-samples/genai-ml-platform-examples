"""Test: the demo console is self-contained, offline, and cannot be made to lie.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_demo_console

The console is the one artifact an audience sees directly, and it is the only part of
this demo nobody in the room can audit while it is on screen. Three properties carry
that weight, so each is pinned here:

  1. It works with no network. No CDN, no web font, no fetch. A page that reloads
     assets is a page that can fail on conference wifi, and `file://` blocks fetching a
     sibling JSON anyway, which is why the feed is inlined at build time.

  2. Feed values cannot become markup. The feed carries raw model output and retrieved
     passage text. Either could contain `</script>` or an onerror attribute, by accident
     or because someone put it in a support ticket. The template renders every value with
     textContent, and the inliner escapes `<`, so a value is always a value.

  3. It renders figures rather than deriving them. The numbers on screen are the feed's
     `fmt` strings, which `evidence.Metric.fmt` produced in the notebook, which means
     local_checks.check_demo_feed guards what the audience reads.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "local")
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="aim363-console-test-"))
os.environ["DEMO_STATE_DIR"] = str(_TMP)

from reinvent_demo import demo_console, demo_feed, evidence as ev  # noqa: E402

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


TEMPLATE = demo_console.TEMPLATE_PATH.read_text()


def _inlined_feed(html: str) -> dict:
    """Recover the feed from a built page the way the browser does."""
    m = re.search(r'<script type="application/json" id="feed">(.*?)</script>',
                  html, re.DOTALL)
    assert m, "no feed block in the built page"
    return json.loads(m.group(1))


# --------------------------------------------------------------------------
# 1 -- offline and self-contained
# --------------------------------------------------------------------------


def test_no_external_resources() -> None:
    """Nothing is loaded over the network, so the page cannot fail on wifi."""
    for pattern, what in ((r"https?://[^\s\"'<]+", "an absolute URL"),
                          (r"<link\b", "a <link> element"),
                          (r"<script\b[^>]*\bsrc=", "an external script"),
                          (r"<img\b", "an <img> element"),
                          (r"@import", "a CSS @import"),
                          (r"\bfetch\s*\(", "a fetch() call"),
                          (r"XMLHttpRequest", "an XHR")):
        hits = re.findall(pattern, TEMPLATE)
        check(not hits, f"the template contains no {what}"
                        + (f" (found {hits[:2]})" if hits else ""))


def test_built_page_is_one_file() -> None:
    """Build, then confirm the page carries its own data."""
    html = demo_console.build({"schema": 1, "generated_at": "t", "mode": "local",
                               "namespace": "", "source": {}, "moments": {},
                               "scoreboard": {"rows": [], "findings": [], "modes": []},
                               "triage_divergence": [], "read_errors": []})
    check(demo_console.FEED_TOKEN not in html, "the placeholder is fully substituted")
    check(_inlined_feed(html)["mode"] == "local", "and the feed parses back out of the page")


def test_the_placeholder_appears_exactly_once() -> None:
    """Two placeholders means two copies of the feed, and one of them in the wrong place.

    The template's opening comment named the token while explaining it, so a blanket
    replace wrote the whole feed into that comment as well: the built file was 6.5 MB
    instead of 3.5 MB. The escaping that protects the script block does not apply inside
    an HTML comment, so that copy also sat somewhere a feed value could break out of.
    """
    check(TEMPLATE.count(demo_console.FEED_TOKEN) == 1,
          f"the template has one placeholder "
          f"(found {TEMPLATE.count(demo_console.FEED_TOKEN)})")
    broken = _TMP / "twice.html"
    broken.write_text(f"<html>{demo_console.FEED_TOKEN} and "
                      f"{demo_console.FEED_TOKEN}</html>")
    original = demo_console.TEMPLATE_PATH
    demo_console.TEMPLATE_PATH = broken
    try:
        demo_console.build({"mode": "aws"})
        raised = ""
    except RuntimeError as exc:
        raised = str(exc)
    finally:
        demo_console.TEMPLATE_PATH = original
    check("2 times" in raised,
          f"and build() refuses a template with two ({raised[:60]!r})")


def test_html_comments_are_balanced() -> None:
    """A stray comment terminator in the prose dumps the rest of the comment on screen.

    This happened while writing the comment that warns about it: the sentence used the
    literal closing sequence as an example, which ended the comment early and rendered
    several paragraphs of design notes across the top of the page. Counting openings
    against closings catches it without the test needing to contain either token.
    """
    opens = TEMPLATE.count("<!" + "--")
    closes = TEMPLATE.count("-" + "->")
    check(opens == closes,
          f"every comment opening has exactly one closing (opens {opens}, "
          f"closes {closes})")
    check(opens >= 1, "and the design notes are still there to be read")


def test_missing_placeholder_is_an_error_not_an_empty_board() -> None:
    """A template that lost its token must fail loudly, not render nothing."""
    original = demo_console.TEMPLATE_PATH
    broken = _TMP / "broken.html"
    broken.write_text("<html><body>no token here</body></html>")
    demo_console.TEMPLATE_PATH = broken
    try:
        demo_console.build({})
        raised = ""
    except RuntimeError as exc:
        raised = str(exc)
    finally:
        demo_console.TEMPLATE_PATH = original
    check("placeholder" in raised,
          f"build() raises when the placeholder is gone ({raised[:60]!r})")


# --------------------------------------------------------------------------
# 2 -- feed values cannot become markup
# --------------------------------------------------------------------------


def test_script_close_in_a_value_cannot_break_out() -> None:
    """A model answer containing </script> must not end the JSON block."""
    hostile = "</script><script>window.__owned=1</script>"
    feed = {"schema": 1, "generated_at": "t", "mode": "aws", "namespace": "",
            "source": {}, "moments": {}, "triage_divergence": [], "read_errors": [],
            "scoreboard": {"rows": [], "findings": [], "modes": []},
            "evil": hostile}
    html = demo_console.build(feed)
    body = re.search(r'id="feed">(.*?)</script>', html, re.DOTALL).group(1)
    check("</script" not in body, "no literal </script sequence survives in the block")
    check("\\u003c" in body, "the < characters are unicode-escaped instead")
    check(_inlined_feed(html)["evil"] == hostile,
          "and JSON.parse still yields the original string, unchanged")


def test_line_separators_are_escaped() -> None:
    """U+2028/9 are newlines to a JS parser but not to json.dumps."""
    html = demo_console.build({"schema": 1, "generated_at": "t", "mode": "aws",
                               "namespace": "", "source": {}, "moments": {},
                               "scoreboard": {"rows": [], "findings": [], "modes": []},
                               "triage_divergence": [], "read_errors": [],
                               "sep": "a\u2028b\u2029c"})
    body = re.search(r'id="feed">(.*?)</script>', html, re.DOTALL).group(1)
    check("\u2028" not in body and "\u2029" not in body,
          "no raw line/paragraph separator reaches the script block")
    check(_inlined_feed(html)["sep"] == "a\u2028b\u2029c", "and the value round-trips")


def test_template_never_uses_innerhtml() -> None:
    """Every feed value reaches the screen through textContent."""
    for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                "eval(", "new Function"):
        check(bad not in TEMPLATE, f"the template does not use {bad}")


# --------------------------------------------------------------------------
# 3 -- it renders, it does not derive
# --------------------------------------------------------------------------


def test_figures_come_from_fmt() -> None:
    """The screen shows the string the notebook formatted, not its own formatting."""
    ev.reset()
    ev.metric("daily_cost", "Serving cost per day", ev.CURRENT, 6.77, unit="$",
              lower_is_better=True, echo=False)
    ev.metric("daily_cost", "Serving cost per day", ev.GOVERNED, 4.20, unit="$",
              lower_is_better=True, echo=False)
    feed = demo_feed.build()
    html = demo_console.build(feed)
    row = next(r for r in _inlined_feed(html)["scoreboard"]["rows"]
               if r["key"] == "daily_cost")
    check(row["governed"]["fmt"] == "$4.20",
          "the inlined row carries evidence's own formatted string")
    # toFixed / toLocaleString / Intl would mean the page re-formats a number itself,
    # and a rounding difference there would put a figure on screen that no guard checks.
    for bad in ("toFixed", "toLocaleString", "Intl.NumberFormat", "Math.round"):
        check(bad not in TEMPLATE, f"the template does not call {bad}")


def test_illustrative_cost_wording_is_present() -> None:
    """Cost figures must be labelled wherever they surface."""
    lowered = TEMPLATE.lower()
    check("illustrative" in lowered, "the template labels cost figures illustrative")
    check("not live pricing" in lowered, "and says they are not live pricing")
    check(lowered.count("illustrative") >= 3,
          f"on every cost surface, not just one ({lowered.count('illustrative')} mentions)")


def test_rehearsal_banner_exists_for_local_mode() -> None:
    """A local run must never be mistaken for model evidence."""
    check("rehearsal" in TEMPLATE.lower(), "the template has a rehearsal banner")
    check("not model evidence" in TEMPLATE.lower(),
          "which states that local figures are not model evidence")


def test_beat1_renders_the_divergence_record() -> None:
    """Beat 1's two panes come from one `divergence` artifact, not from two guesses.

    The earlier Beat 1 paired a knowledge base answer with a triage route and inferred
    the stale side by finding a snapshot whose class differed. That pairing survives as
    a fallback, but the pane it feeds is reconstructed; a divergence record holds both
    answers and the version each app read in a single artifact the run wrote itself.
    """
    check("MOMENTS.divergence" in TEMPLATE,
          "Beat 1 reads the divergence moment from the feed")
    check("function beat1Divergence(" in TEMPLATE and "beat1Divergence()" in TEMPLATE,
          "and selects a record with a named function the beat calls")
    check("function beat1Pair(" in TEMPLATE and "renderTriagePair(" in TEMPLATE,
          "the triage pairing is kept as the fallback, not deleted")
    # Moments accumulate across runs; the scoreboard is overwritten by the newest one.
    # Without this tiebreak the pane showed an earlier run's pair above current figures.
    check(re.search(r"localeCompare\(String\(a\.ts", TEMPLATE) is not None,
          "equally-ranked records are broken by recency, so the pane and the figures "
          "below it come from the same run")
    check("capture_divergence" in TEMPLATE,
          "and the empty state names the capture that would fill the beat")


def _scene(tab_marker: str) -> str:
    """The source of one scene, from its tab label to the next SCENES.push."""
    start = TEMPLATE.index(tab_marker)
    tail = TEMPLATE[start:]
    end = tail.find("SCENES.push(")
    return tail if end < 0 else tail[:end]


def test_no_internal_kicker_above_the_title() -> None:
    """Each screen led with "BEAT 1", which is the script's word, not the audience's.

    The highlighted nav tab already says which screen this is, so the kicker only
    repeated it in insider vocabulary. `beat` stays the name in the code and the docs,
    where it is the correct term for a narrative unit; it is a display string that was
    never meant to be one.
    """
    check('el("div", "beat"' not in TEMPLATE, "no kicker element is rendered")
    check(not re.search(r'^\s*beat:\s*"', TEMPLATE, re.M),
          "and no scene carries a beat label to render")
    check(not re.search(r"^\s*\.beat\s*\{", TEMPLATE, re.M),
          "with the style rule removed rather than left dangling")
    # The nav is what tells an audience where they are, so it has to still be there.
    check('tab: "1 \\u00b7 The problem"' in TEMPLATE,
          "the numbered nav tab still names the screen")


def test_beat1_shows_the_fragmented_column_only() -> None:
    """Beat 1 is the problem. It must not render the governed result beside it.

    Every figure card used to show `current -> governed`, so the first screen of the talk
    carried a green 100% while the presenter was saying nothing was broken yet. It also
    spent Beat 5's payoff, which shows the same rows again in its table.
    """
    beat1 = _scene('tab: "1 \\u00b7 The problem"')
    calls = re.findall(r"figure\(([^)]*)\)", beat1)
    check(len(calls) >= 3, f"Beat 1 renders its figures ({len(calls)} found)")
    for call in calls:
        check('phase: "current"' in call,
              f"figure({call.strip()[:46]}) asks for the current phase only")
    # The before/after belongs to the closing board, so it must still be there.
    beat5 = _scene('tab: "5 \\u00b7 Scorecard"')
    check("r.current" in beat5 and "r.governed" in beat5,
          "Beat 5 still shows both columns, which is where the arrows were earned")


def test_a_single_phase_card_never_borrows_the_other_phase() -> None:
    """A missing current record must read as missing, not as the governed number.

    The failure this prevents is quiet and the number would look right: a current-only
    card falling back to `row.governed` would put the fixed figure on the problem screen
    with nothing on it saying so.
    """
    branch = TEMPLATE.split("if (o.phase) {", 1)[1].split("const pair =", 1)[0]
    # Comments out, so this reads the code and not the prose explaining it. Checking the
    # raw text failed on the comment that names the very thing the branch must not do.
    code = "\n".join(re.sub(r"//.*$", "", line) for line in branch.split("\n"))
    check("governed" not in code,
          "the single-phase branch never names the other phase")
    check("not filled in from the" in code,
          "and says so when the phase it was asked for has no record")
    # `note` describes the move between phases, so a one-sided card must not print it.
    check("row.note" not in code,
          "a one-sided card does not print the before/after note")


def test_beat2_shows_one_passage_and_counts_the_rest() -> None:
    """Beat 2 listed four chunks of one file, each labelled as a source.

    `source_uri` names the file a chunk came from, so the same uri repeated and looked
    like a duplicate. On a real record, 18 of 19 passages came from
    product_descriptions.jsonl and the scores fell from 0.89 to 0.44 after the second.
    The claim on that screen is about the version prefix in the uri, not about a ranking.
    """
    beat2 = _scene('tab: "2 \\u00b7 Governed update"')
    check("Top-ranked passage" in beat2, "one passage is shown, named as a passage")
    check("more passage(s) returned" in beat2, "and the rest are counted")
    check("repeat the same uri" in beat2,
          "with the repeated uri explained rather than left looking like a bug")
    check("cits.slice(1)" in beat2, "the count covers everything after the first")
    # Counted off the records. A passage from outside the governed prefix must not be
    # folded into a reassuring total.
    check("filter(x => x.is_governed_version)" in beat2,
          "the governed count is filtered from the records, not assumed")


def test_retrieval_scores_and_snippets_are_labelled_honestly() -> None:
    """Two numbers that were saying more than they meant.

    A raw score reached a projector as 0.8657054901123047. And `snippet` is a 160
    character window on a chunk that can start mid-record, so calling it a "line" made a
    chunk boundary read as an answer about the wrong product.
    """
    check("score_fmt" in TEMPLATE, "scores render from a preformatted string")
    check("top.score" not in TEMPLATE.replace("top.score_fmt", ""),
          "and the raw score is never rendered")
    check("first 160 characters of that passage" in TEMPLATE,
          "the snippet says it is a truncated window on a passage")
    check("first retrieved line" not in TEMPLATE,
          "and no longer calls a mid-record chunk a line")
    check(TEMPLATE.count("first 160 characters of that passage") == 2,
          "on both surfaces that show a snippet")


def test_console_reads_agree_rather_than_deciding_it() -> None:
    """The console must not compare the two verdicts itself.

    `demo_capture.capture_divergence` computes `agree` when it writes the record, and an
    answer it could not read makes that None. A template that compared `left.verdict` to
    `right.verdict` on screen would turn an unreadable answer into a disagreement, which
    is the same mistake `bedrock._extract_bool` dropped its `default` parameter to avoid.
    """
    hits = re.findall(r"\.verdict\s*===?\s*([A-Za-z_$][\w.$]*)", TEMPLATE)
    allowed = {"null", "undefined"}
    check(set(hits) <= allowed,
          f"verdicts are only tested against null/undefined, never each other "
          f"(found {sorted(set(hits) - allowed)})")
    for token in ("d.agree === null", "d.agree === true"):
        check(token in TEMPLATE, f"the record's own verdict comparison is read ({token})")
    check("Could not be read" in TEMPLATE,
          "an unreadable answer is rendered as unreadable, not as a no")


def test_beat3_renders_the_gate_and_does_not_overclaim_it() -> None:
    """Beat 3 shows the gate's own verdict, and says whether it blocked anything.

    This beat used to end in a handoff telling the audience to open an evaluation job and
    read the flagged workload list. No such job exists in AWS mode, so the one
    instruction on screen was unfollowable. It now renders the `gate` moment, and reads
    `enforced` off the record rather than letting the layout imply enforcement.
    """
    check("MOMENTS.gate" in TEMPLATE, "Beat 3 reads the gate moment from the feed")
    check("function renderGate(" in TEMPLATE, "with a dedicated renderer")
    check("g.enforced" in TEMPLATE,
          "and reads whether the gate was enforced from the record")
    check("did not block" in TEMPLATE,
          "saying so plainly when it was not")
    # Four states, all read off the record: held and released, held and waiting,
    # promotion acted without a hold, and no block at all. A headline that could only
    # say one of them would be asserting rather than reporting.
    for phrase in ("held the rollout, then it was released",
                   "is holding the rollout",
                   "Promotion acted on this gate",
                   "did not block"):
        check(phrase in TEMPLATE, f"the headline can say {phrase!r}")
    check("g.held" in TEMPLATE and "g.approved" in TEMPLATE,
          "and the hold and the approval are read separately")
    check("No governed pass was recorded for this gate" in TEMPLATE,
          "a run that stopped at the gate is explained, not shown as broken")
    check("a.remediated" in TEMPLATE,
          "each release action renders the record's own derived verdict")
    check("What the release changed" in TEMPLATE,
          "under a label that says what the list is")
    check("open the evaluation output" not in TEMPLATE.lower(),
          "the handoff to a job that does not exist is gone")
    # Scores arrive formatted, like every other figure on the board.
    check("score_fmt" in TEMPLATE and "threshold_fmt" in TEMPLATE,
          "gate scores are rendered from preformatted strings")
    check("r.score *" not in TEMPLATE and "r.score*" not in TEMPLATE,
          "and the template never does arithmetic on a score")
    check("capture_gate" in TEMPLATE,
          "the empty state names the capture that would fill the pane")


def test_a_rehearsal_pane_says_so() -> None:
    """A carried local record must be labelled where it is rendered, not only up top."""
    check("from_rehearsal" in TEMPLATE, "the template checks the rehearsal tag")
    check("From the local rehearsal" in TEMPLATE,
          "and labels the pane it renders from one")
    check(TEMPLATE.lower().count("not model evidence") >= 2,
          "the pane repeats the claim the top banner makes, so a scrolled-past "
          "banner cannot leave a rehearsal pane looking live")


def test_a_divergence_record_survives_into_the_page() -> None:
    """Capture, build the feed, build the page: the beat's inputs must all arrive."""
    ev.reset()
    ticket = {"ticket_id": "T-1", "product_id": "P-1", "channel": "app",
              "intent": "return_intent", "product_name": "Widget 1",
              "customer_tier": "standard", "repeat_contact_count": 2,
              "weeks_since_order": 3, "transcript": "can i return this"}
    from reinvent_demo import demo_capture  # local: writes under the tmp state dir
    demo_capture.capture_divergence(
        "P-1", ticket,
        demo_capture.AppAnswer(app="chat", reads="RAG index", source_version="v2",
                               verdict=False, detail="hazmat drop-off only"),
        demo_capture.AppAnswer(app="refund", reads="product_lookup tool cache",
                               source_version="v1", verdict=True,
                               detail="within 30-day window"))
    feed = demo_feed.build()
    rows = feed["moments"]["divergence"]
    check(len(rows) == 1, f"the feed carries the divergence record ({len(rows)} found)")
    d = rows[0]
    check(d["agree"] is False and d["versions_differ"] is True,
          "with the comparison the capture made, not one the page has to make")
    inlined = _inlined_feed(demo_console.build(feed))["moments"]["divergence"][0]
    for field in ("product_id", "ticket", "left", "right", "agree", "versions_differ"):
        check(field in inlined, f"and the page's copy keeps `{field}`")
    check(inlined["left"]["detail"] == "hazmat drop-off only",
          "including the app's own wording, verbatim")
    for path in demo_capture.DEMO_DIR.glob("divergence.*.json"):
        path.unlink()


def test_redaction_replaces_identifiers_and_records_what_it_did() -> None:
    """A copy built for a repository may rewrite identifiers. It may not do so silently.

    Beat 2's claim is that the version prefix in a source uri is something an app can be
    held to, which invites checking it. Once the account id in that uri is rewritten it
    no longer resolves, so the page has to say so. A console quietly showing a fabricated
    account number would be the one screen here that cannot be trusted.
    """
    # Rules passed in, not taken from the environment. `redaction_rules()` derives the
    # account from the configured bucket, which is correct for a real run and makes a
    # test depend on ambient config; what this test is about is the substitution and the
    # record of it. The derivation has its own guard in test_no_account_defaults.
    rules = (("aws account id", "123456789012", "111111111111"),
             ("local home directory", "/home/someone", "/Users/demo"))
    feed = {"schema": 1, "generated_at": "t", "mode": "aws", "namespace": "",
            "source": {"evidence_dir": "/home/someone/wk/.demo_state/evidence"},
            "scoreboard": {"rows": [{"key": "daily_cost",
                                     "governed": {"fmt": "$9.22"}}],
                           "findings": [], "modes": ["aws"]},
            "moments": {"catalog": [{"citations": [
                {"source_uri": "https://bkt-123456789012.s3.amazonaws.com/x/v2/p.jsonl"}]}]},
            "triage_divergence": [], "read_errors": []}
    out = demo_console.redact(feed, rules)
    blob = json.dumps(out)
    check("123456789012" not in blob, "the account id is gone from every value")
    check("111111111111" in blob, "replaced with the placeholder")
    check("/home/someone" not in blob, "and the home path is gone too")
    by = {r["what"]: r for r in out["redacted"]}
    check(by["aws account id"]["occurrences"] == 1,
          f"with each substitution counted ({by['aws account id']})")
    check(by["local home directory"]["occurrences"] == 1, "including the home path")
    # Figures and answers are what the board exists to show, so they must not move.
    check(out["scoreboard"]["rows"][0]["governed"]["fmt"] == "$9.22",
          "no measured figure is touched")
    check(out["moments"]["catalog"][0]["citations"][0]["source_uri"].endswith("/v2/p.jsonl"),
          "and the governed version prefix survives, which is the beat's whole claim")
    # The original must not be mutated: the console writes both copies in one run.
    check("123456789012" in json.dumps(feed),
          "the input feed is left alone, so an unredacted build is still possible")


def test_a_rule_that_matched_nothing_reports_zero() -> None:
    """Counting, not asserting. A rule reporting success it did not have is worse than
    a rule that reports nothing."""
    out = demo_console.redact({"mode": "aws", "x": "nothing to see"},
                              (("aws account id", "123456789012", "111111111111"),))
    for r in out["redacted"]:
        check(r["occurrences"] == 0,
              f"{r['what']} reports zero rather than implying a scrub")


def test_a_regressed_row_explains_itself_on_the_scorecard() -> None:
    """The closing board had one red row and nothing beside it.

    "regressed -574%" on a screen of green rows reads as "governance made this worse",
    which is not what it measures. The explanation was in the feed the whole time: the
    notebook writes `detail` from the measured tokens. The table rendered a label, two
    figures and the note, and dropped it.

    Only regressed rows, keyed off evidence's own note, so a future regression explains
    itself without this template naming a metric.
    """
    beat5 = _scene('tab: "5 \\u00b7 Scorecard"')
    # Match the assignment itself, not just a mention of the test. The first version of
    # this check passed against `const why = false && note.startsWith("regressed")`,
    # which renders nothing: a guard that a disabled feature satisfies is not a guard.
    check(re.search(r'const why = note\.startsWith\("regressed"\)', beat5) is not None,
          "the explanation is gated on evidence's own note and nothing else")
    check(".detail" in beat5, "and renders the notebook's own detail, not its own prose")
    check("colSpan = 4" in beat5, "across the full width, under the row it explains")
    check("tr.why" in TEMPLATE, "with a style that reads as a continuation of that row")
    # It must not fire on every row: 15 rows each gaining a second line would double
    # the height of the one table an audience actually reads.
    check("improved" not in beat5.split('note.startsWith("regressed")')[1][:120],
          "an improved row adds no second line")


def test_capping_keeps_what_the_beats_select_and_the_counts_honest() -> None:
    """Trimming is a size decision. It must not change a beat or understate a run.

    A live pass captures hundreds of records and the console renders one per beat: 258
    catalog records at ~9 KB each were 2.35 MB of a 3.61 MB feed, inlined into a 3.5 MB
    file that gets committed and does not delta-compress. Capping cut it to 225 KB.

    Both ends of each list are kept, because the selectors read from both: Beat 2 takes
    the first catalog record in feed order, Beats 1 and 3 take the newest divergence and
    gate. Keeping one end would quietly change which record a beat displays.
    """
    rows = [{"product_id": f"P-{i}", "ts": f"t{i:03d}", "cited_governed": i == 0}
            for i in range(40)]
    feed = {"schema": 1, "generated_at": "t", "mode": "aws", "namespace": "", "source": {},
            "scoreboard": {"rows": [], "findings": [], "modes": ["aws"]},
            "moments": {"catalog": rows, "divergence": rows[:3], "gate": rows[:1],
                        "triage": rows, "refund": rows, "orchestration": rows},
            "triage_divergence": rows, "read_errors": []}
    capped = demo_feed.cap_moments(feed, keep=6)

    check(len(capped["moments"]["catalog"]) == 12,
          f"a long list is trimmed to both ends ({len(capped['moments']['catalog'])})")
    kept = [r["product_id"] for r in capped["moments"]["catalog"]]
    check(kept[0] == "P-0", f"the first record survives, which Beat 2 selects ({kept[0]})")
    check(kept[-1] == "P-39", f"and the last, which Beats 1 and 3 select ({kept[-1]})")
    check(len(capped["moments"]["divergence"]) == 3,
          "a list already shorter than the cap is untouched")
    # The counts a reader sees must describe the run, not the file.
    check(capped["moment_counts"]["catalog"] == 40,
          f"the true count is preserved ({capped['moment_counts']['catalog']})")
    check("momentCount(" in TEMPLATE and "FEED.moment_counts" in TEMPLATE,
          "and the template reads counts from there, not from the trimmed length")
    check(re.search(r'MOMENTS\.catalog \|\| \[\]\)\.length', TEMPLATE) is None,
          "no displayed count is taken from a capped list")
    # The input must not be mutated: the uncapped feed is still exported to disk.
    check(len(feed["moments"]["catalog"]) == 40,
          "the original feed is left intact")
    check(capped["capped"]["keep_per_end"] == 6,
          "and the file records that it was trimmed, and by how much")


def test_a_redacted_copy_discloses_it_in_the_provenance_bar() -> None:
    """The disclosure lives in the footer, not in a banner over the first beat.

    It has to exist somewhere: Beat 2's claim is that the version prefix in a source uri
    is something an app can be held to, which invites checking it, and a rewritten uri
    does not resolve. It does not have to sit on screen during the beat. The provenance
    bar is where this board already states where its numbers came from, so a line saying
    which identifiers were changed belongs on the same shelf.
    """
    prov = TEMPLATE.split("function renderProvenance(", 1)[1].split("\nfunction ", 1)[0]
    check("FEED.redacted" in prov, "the provenance bar reads what was redacted")
    check("will not resolve" in prov,
          "and says a source uri on the page cannot be looked up")
    check("r.occurrences > 0" in prov,
          "a rule that changed nothing adds no footer item")
    check("function renderRedaction(" not in TEMPLATE,
          "and no banner renderer is left behind over the first beat")


def test_the_footer_is_one_line_of_what_a_reader_can_act_on() -> None:
    """Two absolute state-dir paths wrapped the footer onto three rows.

    A path on the presenter's laptop is not checkable by an audience, and anyone auditing
    the file already knows the state dir. The provenance those paths were carrying is
    better served inside the beats, which name their own artifacts: Beat 1 prints the
    divergence filename, Beat 2 the full governed s3 uri, Beat 3 the gate filename.
    """
    prov = TEMPLATE.split("function renderProvenance(", 1)[1].split("\nfunction ", 1)[0]
    for gone in ("evidence_dir", "demo_dir"):
        check(gone not in prov, f"the footer no longer prints {gone}")
    for kept in ("FEED.mode", "FEED.generated_at", "FEED.schema"):
        check(kept in prov, f"it still states {kept}, which changes how the board reads")
    css = TEMPLATE.split("footer {", 1)[1].split("}", 1)[0]
    check("white-space: nowrap" in css, "the footer cannot wrap onto a second row")
    check("flex-wrap: wrap" not in css, "and the rule that let it wrap is gone")
    # The in-beat provenance is what replaces the paths, so it has to still be there.
    check("artifact: " in TEMPLATE or "_file" in TEMPLATE,
          "the beats still name the artifact each pane came from")


def test_absent_data_is_explained_not_filled_in() -> None:
    """With no moments captured, Beat 1 must say so rather than invent a pane."""
    ev.reset()
    feed = demo_feed.build()
    check(all(v == [] for v in feed["moments"].values()),
          "the test feed has no captured moments")
    check("function absent(" in TEMPLATE,
          "the template has a dedicated renderer for missing records")
    check("no paired records" in TEMPLATE,
          "and Beat 1 names the condition when it cannot pair two panes")


def main() -> int:
    print("test_demo_console: self-contained, offline, and unable to lie")
    try:
        test_no_external_resources()
        test_built_page_is_one_file()
        test_the_placeholder_appears_exactly_once()
        test_html_comments_are_balanced()
        test_missing_placeholder_is_an_error_not_an_empty_board()
        test_script_close_in_a_value_cannot_break_out()
        test_line_separators_are_escaped()
        test_template_never_uses_innerhtml()
        test_figures_come_from_fmt()
        test_illustrative_cost_wording_is_present()
        test_rehearsal_banner_exists_for_local_mode()
        test_beat1_renders_the_divergence_record()
        test_no_internal_kicker_above_the_title()
        test_beat1_shows_the_fragmented_column_only()
        test_a_single_phase_card_never_borrows_the_other_phase()
        test_beat2_shows_one_passage_and_counts_the_rest()
        test_retrieval_scores_and_snippets_are_labelled_honestly()
        test_console_reads_agree_rather_than_deciding_it()
        test_beat3_renders_the_gate_and_does_not_overclaim_it()
        test_a_rehearsal_pane_says_so()
        test_a_divergence_record_survives_into_the_page()
        test_redaction_replaces_identifiers_and_records_what_it_did()
        test_a_rule_that_matched_nothing_reports_zero()
        test_a_regressed_row_explains_itself_on_the_scorecard()
        test_capping_keeps_what_the_beats_select_and_the_counts_honest()
        test_a_redacted_copy_discloses_it_in_the_provenance_bar()
        test_the_footer_is_one_line_of_what_a_reader_can_act_on()
        test_absent_data_is_explained_not_filled_in()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all demo-console checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
