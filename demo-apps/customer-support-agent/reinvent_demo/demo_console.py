"""Build the demo console: one self-contained HTML file, no server, no network.

Five scenes, one per demo beat (talk section 5). Beat 1 is the reason this exists at all:
it needs chat and triage answering about the same product side by side, at the same time,
and notebook cells run one after another.

    python3 -m reinvent_demo.demo_console          # build, print where it went
    python3 -m reinvent_demo.demo_console --open    # build and open it

The console reads `demo_feed.json`'s contents, which this module inlines into the HTML at
build time rather than fetching at page load. Two reasons, both about the recording:

  * A page on `file://` cannot `fetch()` a sibling JSON file -- browsers block it -- so a
    fetching console would need a local web server running during the take. Inlining
    means the file opens by double-click.
  * No network of any kind: no CDN, no web font, no XHR. Nothing to time out on
    conference wifi.

The cost is that the HTML holds a snapshot. Re-export the feed, rebuild the console. The
build prints the feed's own export timestamp so a stale page is visible rather than
assumed fresh.

Division of labour, unchanged from `demo_feed`: the notebooks compute, `demo_feed`
exports, `console.html` renders. This module only substitutes one into the other, and the
template's figures are the feed's `fmt` strings, so `local_checks.check_demo_feed` guards
what the screen shows.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import webbrowser

from . import config, demo_feed

TEMPLATE_PATH = pathlib.Path(__file__).resolve().parent / "console.html"

# The one token the template exposes for substitution.
FEED_TOKEN = "__DEMO_FEED_JSON__"

# Records kept from each end of every moment list. The console renders one per beat; a
# live pass captures hundreds, and all of them used to be inlined into a committed file
# that does not delta-compress. Both ends, because Beat 2 reads the first catalog record
# and Beats 1 and 3 read the newest divergence and gate.
CAP_PER_END = 6

# Output goes next to the feed and the slide, under the state dir: a rendering, not a
# receipt, so it is not namespaced (see config.state_path).
CONSOLE_PATH = config.ARTIFACT_DIR / "demo_console.html"


def _account_id() -> str:
    """The AWS account id to redact, discovered rather than written down.

    `DEMO_REDACT_ACCOUNT` wins. Otherwise it comes off the end of the configured bucket,
    because a SageMaker Unified Studio domain bucket is named `...-<account-id>`. Returns
    "" when neither is available, and the rule then matches nothing and reports zero.

    This was the author's account id as a literal, which is wrong twice over in a
    published repo: it ships an identifier nobody needs, and it would redact the author's
    account instead of the account the reader actually ran in.
    """
    explicit = config._env("DEMO_REDACT_ACCOUNT")
    if explicit:
        return explicit.strip()
    tail = (config.AWS.bucket or "").rsplit("-", 1)[-1]
    return tail if tail.isdigit() and len(tail) == 12 else ""


def redaction_rules() -> tuple[tuple[str, str, str], ...]:
    """What `--redact` replaces, and with what, for THIS machine and account.

    Ordered, because a later pattern may be a substring of an earlier one: a bucket name
    contains the account id, so the account id is rewritten first and anything matching
    the rewritten form follows.

    Only identifiers. Nothing here touches a measured figure, an answer, or a version
    prefix, because those are the things the console exists to show. A rule whose source
    value is empty is dropped rather than matching everything.
    """
    home = str(pathlib.Path.home())
    candidates = (
        ("aws account id", _account_id(), "111111111111"),
        # The domain and project identify a SageMaker Unified Studio tenancy, and they
        # appear in every governed source uri on the board -- 4,705 times in one build.
        # Left in, a published copy carried them even though the account beside them had
        # been replaced, which is a half-redaction: enough to look careful and not enough
        # to be. Replacements are deliberately too short to match the publish scan's
        # `dzd-[a-z0-9]{10,}` shape, so a reader can see they are placeholders.
        ("datazone domain id", config.AWS.domain_id, "dzd-example"),
        ("smus project id", config.AWS.project_id, "exampleproject"),
        ("local home directory", home, "/Users/demo"),
    )
    return tuple((label, needle, repl) for label, needle, repl in candidates if needle)


def redact(feed: dict, rules: "tuple[tuple[str, str, str], ...] | None" = None) -> dict:
    """Return a copy of the feed with identifiers replaced, and a record of what changed.

    For a feed that gets committed to a repository. The console's claim is that a source
    uri can be checked, so rewriting one is a real cost: the uri on screen no longer
    resolves. That is why every substitution is counted into `feed["redacted"]` and the
    page renders a notice from it. A console that quietly showed a fabricated account
    number would be the one screen in this demo that cannot be trusted, which is worse
    than showing the real one.

    Replaces in keys and values, recursively. Counts occurrences rather than asserting
    success, so a rule that matched nothing is visible as zero instead of implying it
    scrubbed something.
    """
    rules = rules if rules is not None else redaction_rules()
    counts: dict[str, int] = {label: 0 for label, _, _ in rules}

    def walk(node):
        if isinstance(node, str):
            out = node
            for label, needle, replacement in rules:
                if needle and needle in out:
                    counts[label] += out.count(needle)
                    out = out.replace(needle, replacement)
            return out
        if isinstance(node, dict):
            return {walk(k): walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    out = walk(feed)
    out["redacted"] = [
        {"what": label, "replaced_with": replacement, "occurrences": counts[label],
         # Formatted here, like every other figure the console shows. The template is
         # barred from calling toLocaleString, and a test enforces it, so that a number
         # on screen is always a string some Python code produced and a guard can check.
         "occurrences_fmt": f"{counts[label]:,}"}
        for label, _, replacement in rules
    ]
    return out


def _inline_json(feed: dict) -> str:
    """Serialise the feed for a `<script type="application/json">` block.

    The feed carries raw model output and retrieved passage text. Inside that block the
    only sequence a browser acts on is a literal `</script`, so it is the one thing that
    has to be escaped -- `<` as `\\u003c` does it without changing what `JSON.parse`
    returns. The template reads the block with `textContent` and renders every value with
    `textContent`, so nothing in the feed is ever parsed as markup.
    """
    return (json.dumps(feed, default=str)
            .replace("<", "\\u003c")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029"))


def build(feed: dict | None = None) -> str:
    """Return the console HTML with the feed inlined.

    The placeholder must appear exactly once. It appeared twice -- the template's opening
    comment named it while explaining it -- and a blanket replace wrote the whole feed
    into that comment as well, doubling the file. An HTML comment also ends at the first
    `-->`, and the feed carries raw model output, so one such value would close the
    comment early and spill the rest of the JSON onto the page as text. Counting is
    cheaper than discovering that on a projector.
    """
    template = TEMPLATE_PATH.read_text()
    found = template.count(FEED_TOKEN)
    if found == 0:
        raise RuntimeError(
            f"{TEMPLATE_PATH.name} has no {FEED_TOKEN} placeholder, so the feed cannot be "
            f"inlined. The console would render an empty board.")
    if found > 1:
        raise RuntimeError(
            f"{TEMPLATE_PATH.name} contains {FEED_TOKEN} {found} times. The feed would be "
            f"inlined once per occurrence, bloating the file and, outside the script "
            f"block, exposing it to markup that is not escaped for that context.")
    return template.replace(FEED_TOKEN, _inline_json(feed if feed is not None
                                                      else demo_feed.build()))


def export(path: pathlib.Path | str | None = None, feed: dict | None = None) -> pathlib.Path:
    """Write the console HTML and return its path."""
    dest = pathlib.Path(path) if path else CONSOLE_PATH
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(build(feed))
    return dest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build the AIM363 demo console.")
    ap.add_argument("--out", default=None, help=f"output path (default {CONSOLE_PATH})")
    ap.add_argument("--open", action="store_true", dest="open_it",
                    help="open the built file in the default browser")
    ap.add_argument("--full", action="store_true",
                    help="inline every captured moment instead of trimming for size "
                         f"(default keeps {CAP_PER_END} from each end of every list)")
    ap.add_argument("--redact", action="store_true",
                    help="replace account id and home path with placeholders, and say so "
                         "on the page. For a copy that gets committed.")
    args = ap.parse_args(argv)

    feed = demo_feed.build()
    if not args.full:
        feed = demo_feed.cap_moments(feed, keep=CAP_PER_END)
    if args.redact:
        # Refuse rather than redact less than asked. Deriving the account from the
        # bucket means a shell without DEMO_BUCKET set yields no account rule, and the
        # first build after that change wrote a file carrying the real account id 4,847
        # times while reporting that it had redacted something. A safety flag that
        # quietly does nothing is worse than one that stops.
        if not _account_id():
            raise SystemExit(
                "--redact cannot tell which AWS account to replace. Set "
                "DEMO_REDACT_ACCOUNT to the 12-digit id, or DEMO_BUCKET to the domain "
                "bucket it can be read from. Refusing to write a file that would carry "
                "the account unredacted.")
        feed = redact(feed)
    dest = export(args.out, feed)
    print(f"wrote {dest}  ({dest.stat().st_size / 1024:.0f} KB, self-contained)")
    if args.redact:
        for r in feed["redacted"]:
            print(f"redacted           : {r['what']} -> {r['replaced_with']} "
                  f"({r['occurrences']:,} occurrences)")
        print("the page states this; the source uris on it no longer resolve.")
    print(demo_feed.summary(feed))
    print(f"\nfeed exported at   : {feed['generated_at']}")
    print("rebuild after re-running a notebook, or this page shows the older run.")
    if feed["mode"] == "local":
        print("\nmode is local: the app panes will state that no backend was called.")
    if args.open_it:
        webbrowser.open(dest.resolve().as_uri())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
