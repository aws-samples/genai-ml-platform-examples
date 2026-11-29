# %% [markdown]
# # 03 - The scoreboard
#
# **Runs in:** either (reads only the evidence records)
# **Talk beat:** Beat 5 (scorecard) and §6 (commitment)
#
# Assembles the before/after scoreboard from the JSON evidence records written by
# notebooks 00-02. Every row is **derived from executed code**, not authored by hand --
# "numbers, not claims". Correctness before/after, drift-detection time, token volume,
# cost per day, and cache hit ratio, plus the data-architecture findings underneath.

# %%
import os
import pathlib
import sys


def _cwd_ok():
    try:
        os.getcwd(); return True
    except OSError:
        return False


def _find_package_dir():
    seen, cands = set(), []
    for v in (os.environ.get("DEMO_PACKAGE_DIR"), os.getcwd() if _cwd_ok() else None,
              os.environ.get("PWD"), os.environ.get("HOME"), "/home/sagemaker-user", "/root"):
        if not v:
            continue
        p = pathlib.Path(v).expanduser()
        if str(p) in seen:
            continue
        seen.add(str(p)); cands.append(p)
    for cand in cands:
        for d in [cand, *cand.parents]:
            if (d / "reinvent_demo" / "config.py").is_file():
                return d
    for root in cands:
        for depth in range(1, 4):
            for hit in root.glob("/".join(["*"] * depth) + "/reinvent_demo/config.py"):
                return hit.parent.parent
    return None


_pkg = _find_package_dir()
if _pkg is None:
    raise RuntimeError("Could not locate reinvent_demo; set DEMO_PACKAGE_DIR to the demo/ folder.")
sys.path.insert(0, str(_pkg))
if not _cwd_ok():
    os.chdir(_pkg)
print(f"reinvent_demo package: {_pkg}")

from reinvent_demo import config, demo_feed, evidence  # noqa: E402

# %% [markdown]
# ## The board

# %%
metrics, findings = evidence.load_all()
print(f"{len(metrics)} metric records, {len(findings)} findings "
      f"(modes: {sorted({m.mode for m in metrics})})\n")

evidence.print_console_scoreboard()

# %% [markdown]
# ## Findings behind the numbers
#
# The qualitative data-architecture rows, current vs governed.

# %%
by_key = {}
for f in findings:
    by_key.setdefault(f.key, {})[f.phase] = f
for key, phases in by_key.items():
    cur = phases.get(evidence.CURRENT)
    gov = phases.get(evidence.GOVERNED)
    claim = (gov or cur).claim
    c = cur.outcome if cur else "-"
    g = gov.outcome if gov else "-"
    print(f"  {claim}")
    print(f"      current: {c:8s}  governed: {g}")

# %% [markdown]
# ## Write the slide
#
# Markdown for the closing slide, saved next to the evidence.

# %%
slide = evidence.render_scoreboard("AnyCompany: your data is your AI advantage")
out = config.STATE_DIR / "scoreboard.md"
out.write_text(slide)
print(slide)
print(f"\nwrote {out}")

# %% [markdown]
# ## Export the feed for the demo UI
#
# The markdown slide above is for reading. This next cell writes the same numbers as JSON,
# for a screen to render instead.
#
# `demo_feed.json` carries every scoreboard row with both its raw value and the string the
# notebook printed, plus whichever demo moments the apps captured along the way. It derives
# nothing. A viewer reading it shows exactly what this notebook measured, which is why the
# figures on a screen and the figures in `scoreboard.md` cannot drift apart.
#
# In local mode the moment counts are zero. That is expected: the moments come from the
# real app calls in notebooks 05 and 06, and this rehearsal does not make any.
#
# To see the feed on a screen instead of reading it, build the console from a terminal:
# `python3 -m reinvent_demo.demo_console --open`. It writes one self-contained HTML file
# that opens with no server and no network.

# %%
feed_path = demo_feed.export()
print(f"wrote {feed_path}\n")
print(demo_feed.summary(demo_feed.build()))

# %% [markdown]
# ### Five decisions to take home (§6)
#
# 1. Who owns the data product.
# 2. What belongs in retrieval vs fine-tuning.
# 3. Which task warrants distillation.
# 4. Which workloads move to batch.
# 5. Which business metrics define success.
#
# The scoreboard above is the answer to "how do you know?" for each one.
